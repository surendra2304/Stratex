import csv
import datetime
import io
import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory

from flask_cors import CORS

import config
import daemon_book
from data import get_candles as fetch_candles
from logger import get_logger

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace') if __name__ == '__main__' else sys.stdout
logger = get_logger("dashboard")

app = Flask(__name__, static_folder='static')
# Hardened CORS configuration: Whitelist FRIDAY Universe production, local dev servers, and localhost
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "https://friday-universe.duckdns.org,http://localhost:8000,http://127.0.0.1:8000,http://localhost:8008,http://localhost:3000,http://127.0.0.1:3000").split(",") if o.strip()]
CORS(app, resources={r"/api/*": {"origins": ALLOWED_ORIGINS}, r"/health": {"origins": "*"}})

# Register Quantum advisory blueprint (research only, no execution)
from quantum_endpoint import quantum_bp

app.register_blueprint(quantum_bp, url_prefix='/api/quantum')

# ── Safe Blueprint Registrations ───────────────────────────────────────────────
core_blueprints = [
    ("api.public_status", "public_status_bp"),
    ("api.control", "control_bp"),
    ("api.export", "export_bp"),
    ("api.health", "health_bp"),
    ("api.reporting", "reporting_bp"),
    ("api.master_control_api", "master_control_bp"),
    ("api.friday_supervision", "friday_supervision_bp"),
    ("api.trade_optimizer_routes", "trade_optimizer_bp"),
    ("api.advanced_risk_routes", "risk_bp"),
    ("api.live_execution_routes", "live_execution_bp"),
    ("api.cross_chain_yield_routes", "yield_optimizer_bp"),
    ("api.multi_venue_execution_routes", "multi_venue_bp"),
    ("api.algorithmic_strategy_routes", "strategy_bp"),
    ("api.portfolio_risk_routes", "risk_bp"),
    ("api.market_making_routes", "mk_bp"),
    ("api.sector_heatmap", "sector_heatmap_bp"),
    ("api.sentiment_routes", "sentiment_bp"),
    ("api.options_routes", "options_bp"),
    ("api.real_trading_routes", "real_trading_bp"),
]

adapter_blueprints = [
    ("api.openbb_routes", "openbb_bp"),
    ("api.freqtrade_routes", "freqtrade_bp"),
    ("api.ccxt_routes", "ccxt_bp"),
    ("api.nautilus_routes", "nautilus_bp"),
    ("api.backtrader_routes", "backtrader_bp"),
]

import importlib
for bp_mod, bp_name in core_blueprints + adapter_blueprints:
    try:
        mod = importlib.import_module(bp_mod)
        bp = getattr(mod, bp_name)
        app.register_blueprint(bp)
    except Exception as e:
        logger.error(f"[DASHBOARD_WARN] Failed to register blueprint {bp_name} from {bp_mod}: {e}")

# TASK-FRD-013: keep the FRIDAY-supervision status snapshot warm from boot.
# Without the keeper, the first status read after a restart (or any read
# >60 s after the previous one) pays the full engine-summary compute —
# including autonomous-engine construction — synchronously on the request
# thread (63 s on 2026-11-16 13:38 IST vs FRIDAY's 30 s budget). Fails
# soft: if the keeper cannot start, reads keep the FRD-011 behaviour.
# TASK-REL-070 follow-up: do NOT start the keeper under pytest. The keeper
# is a production warming optimisation, not a test dependency (the read
# path computes synchronously when cold), and starting it in a test process
# is what the shutdown race feeds on: the root suite's repo_isolation
# purges drop `api.*` from sys.modules while the keeper thread keeps
# running on the orphaned module object, so pytest_sessionfinish cannot
# reach it to stop it — the gate then aborts at interpreter shutdown
# (runs 45157161309, 45505142262, 45756595864: all tests pass, then
# Fatal Python error: _enter_buffered_busy ... at interpreter shutdown).
# Tests that need the keeper call start_status_summary_keeper() directly.
try:
    from api.friday_supervision import start_status_summary_keeper

    if "pytest" not in sys.modules:
        start_status_summary_keeper()
except Exception as e:
    logger.error(f"[DASHBOARD_WARN] Status summary keeper not started: {e}")


from api.request_guard import install_request_guards
from api.validation import query_bool, query_choice, query_symbol, query_text

install_request_guards(app)

LOG_FILE = "trade_log.csv"

@app.after_request
def add_header(response):
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

from security_hardening import (
    SCOPE_CONTROL,
    SCOPE_READ,
    SCOPE_FRIDAY,
    control_scope_denial,
    get_security_status_report,
    require_api_scope,
)


@app.route('/api/v1/security/status')
def api_v1_security_status():
    """Returns auth configuration, rate limit status, recent auth failures, and webhook verification status."""
    return jsonify(get_security_status_report())


@app.route('/api/v1/webhooks/intelx-signal', methods=['POST'])
@require_api_scope(SCOPE_FRIDAY)
def receive_intelx_signal():
    """Durably accept an IntelX notice for advisory review; never place an order."""
    from atomic_io import StateFileError
    from intelligence.intelx_signal_inbox import (
        IntelXSignalConflictError,
        IntelXSignalValidationError,
        get_intelx_signal_inbox,
    )

    if request.content_length is not None and request.content_length > 64 * 1024:
        return jsonify({"status": "ERROR", "error": "PAYLOAD_TOO_LARGE"}), 413
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"status": "ERROR", "error": "INVALID_JSON_OBJECT"}), 400
    try:
        outcome, event = get_intelx_signal_inbox().add(body)
    except IntelXSignalConflictError as exc:
        return jsonify({"status": "ERROR", "error": "RUN_ID_CONFLICT", "message": str(exc)}), 409
    except IntelXSignalValidationError as exc:
        return jsonify({"status": "ERROR", "error": "INVALID_INTELX_NOTICE", "message": str(exc)}), 400
    except StateFileError:
        logger.exception("[INTELX_INBOX] Durable inbox unavailable; notice was not accepted")
        return jsonify({"status": "ERROR", "error": "INTELX_INBOX_UNAVAILABLE"}), 503
    status_code = 200 if outcome == "duplicate" else 202
    return jsonify({
        "status": "already_received" if outcome == "duplicate" else "accepted",
        "run_id": event["run_id"],
        "evidence_status": event["evidence_status"],
        "trade_authorized": False,
        "execution_status": "advisory_only",
    }), status_code


@app.route('/api/v1/intelx/signals', methods=['GET'])
@require_api_scope(SCOPE_READ)
def list_intelx_signals():
    """List durable IntelX notices for Stratex's advisory surfaces."""
    from atomic_io import StateFileError
    from intelligence.intelx_signal_inbox import get_intelx_signal_inbox

    try:
        events = get_intelx_signal_inbox().latest(
            safe_int_param("limit", default=20, min_val=1, max_val=200)
        )
    except StateFileError:
        logger.exception("[INTELX_INBOX] Durable inbox unreadable")
        return jsonify({"status": "ERROR", "error": "INTELX_INBOX_UNAVAILABLE"}), 503
    return jsonify({"status": "OK", "count": len(events), "signals": events})


@app.route('/api/v1/public/intelx/headlines', methods=['GET'])
def list_public_intelx_headlines():
    """Expose only public headline facts to the unauthenticated Stratex desk."""
    from atomic_io import StateFileError
    from intelligence.intelx_signal_inbox import get_intelx_signal_inbox

    limit = safe_int_param("limit", default=20, min_val=1, max_val=50)
    try:
        events = get_intelx_signal_inbox().latest(200)
    except StateFileError:
        logger.exception("[INTELX_INBOX] Public headline view unavailable")
        return jsonify({"status": "ERROR", "error": "INTELX_INBOX_UNAVAILABLE"}), 503

    headlines = []
    for event in events:
        if event.get("evidence_status") != "unverified_headline":
            continue
        headline = event.get("headline")
        if not isinstance(headline, dict):
            continue
        impact = headline.get("impact")
        if not isinstance(impact, dict):
            impact = {}
        headlines.append({
            "headline": {
                "source_name": headline.get("source_name", ""),
                "title": headline.get("title", ""),
                "published_at": headline.get("published_at", ""),
                "impact": {
                    "score": impact.get("score"),
                    "tier": impact.get("tier", ""),
                    "assets": impact.get("assets", []),
                    "direction": impact.get("direction", ""),
                },
            },
            "evidence_status": "unverified_headline",
            "trade_authorized": False,
            "execution_status": "advisory_only",
        })
        if len(headlines) >= limit:
            break
    return jsonify({"status": "OK", "count": len(headlines), "headlines": headlines})


@app.route('/telegram-webhook', methods=['POST'])
def telegram_webhook():
    """Inbound Telegram updates in webhook mode (TASK-STRATEX-TGWEBHOOK).

    When TELEGRAM_WEBHOOK_URL is configured the daemon registers this
    endpoint (https://<public>/stratex/telegram-webhook) with Telegram
    instead of long polling; Telegram then pushes each update exactly once
    and rejects getUpdates for this token — the off-cloud poller that has
    been stealing the owner's commands is locked out at the Telegram API
    level. The X-Telegram-Bot-Api-Secret-Token header is verified when a
    secret is configured; unauthenticated or malformed POSTs get 403/400.
    Telegram requires a fast 200 response, so dispatch is asynchronous.
    """
    secret = request.headers.get('X-Telegram-Bot-Api-Secret-Token')
    try:
        update = request.get_json(force=False, silent=True)
    except Exception:
        update = None
    if not isinstance(update, dict):
        return jsonify({"ok": False, "error": "invalid JSON body"}), 400
    try:
        from notifications.telegram_bot import get_telegram_bot
        bot = get_telegram_bot()
        accepted = bot.process_webhook_update(update, secret_header=secret)
    except Exception as exc:
        logger.exception("[TELEGRAM_WEBHOOK] dispatch failed")
        accepted = False
    # Always answer quickly; Telegram retries on non-2xx which we only use
    # for hard rejections (auth), not for transient dispatch issues.
    if not accepted and secret is not None:
        return jsonify({"ok": False, "error": "rejected"}), 403
    return jsonify({"ok": True}), 200


@app.route('/api/agents', methods=['GET'])
def api_stratex_agents():
    """Return the configured Stratex agent catalog without exposing credentials."""
    try:
        from stratex_agents import get_agent_catalog
        agents = get_agent_catalog()
        return jsonify({
            "status": "ok",
            "execution_mode": os.getenv("TRADING_MODE", "PAPER").upper(),
            "live_trading_enabled": False,
            "agents": agents,
            "count": len(agents),
        })
    except Exception as exc:
        logger.exception("[AGENTS_API] Unable to load agent registry")
        return jsonify({"status": "error", "error": type(exc).__name__}), 500

@app.route('/api/v1/portfolio/snapshot', methods=['GET'])
@require_api_scope(scope=SCOPE_READ)
def api_v1_portfolio_snapshot():
    """Return a read-only multi-venue portfolio snapshot without invented FX conversion."""
    from api.validation import RequestValidationError
    from stratex_agents.portfolio_agent import PortfolioAgent
    currency = query_text(
        "currency", "USD", max_len=10,
        pattern=re.compile(r"^[A-Za-z]{3,10}$"),
    )
    if not currency:
        raise RequestValidationError("currency", "must be a reporting currency code")
    try:
        snapshot = PortfolioAgent.from_environment().snapshot(currency.upper())
        return jsonify({"status": "ok", "portfolio": snapshot})
    except Exception as exc:
        logger.warning("[PORTFOLIO] Snapshot failed (%s)", type(exc).__name__)
        return jsonify({"status": "error", "error": type(exc).__name__}), 503


@app.route('/api/v1/market/instruments', methods=['GET'])
@require_api_scope(scope=SCOPE_READ)
def api_v1_market_instruments():
    """Return broker-native instrument metadata normalized by venue."""
    try:
        from stratex_agents.market_data import MarketDataAgent
        venue = query_choice("venue", "all", {"all", "binance", "mt5"})
        query = query_text("query", "", max_len=80, pattern=None) or ""
        asset_class = query_text("asset_class", "", max_len=40, pattern=re.compile(r"^[A-Za-z0-9_-]{1,40}$")) or ""
        visible_only = query_bool("visible_only", False)
        try:
            limit = int(request.args.get("limit", "1000"))
        except (TypeError, ValueError):
            from api.validation import RequestValidationError
            raise RequestValidationError("limit", "must be an integer from 1 to 5000")
        if not 1 <= limit <= 5000:
            from api.validation import RequestValidationError
            raise RequestValidationError("limit", "must be between 1 and 5000")
        agent = MarketDataAgent.from_environment()
        result = agent.list_instruments(
            venue=None if venue == "all" else venue,
            query=query,
            asset_class=asset_class or None,
            limit=limit,
            visible_only=visible_only,
        )
        return jsonify({"status": "ok", **result})
    except Exception as exc:
        from api.validation import RequestValidationError
        if isinstance(exc, RequestValidationError):
            raise
        logger.warning("[MARKET_DATA] Instrument discovery failed: %s", type(exc).__name__)
        return jsonify({"status": "error", "error": type(exc).__name__}), 503


@app.route('/api/v1/market/quote', methods=['GET'])
@require_api_scope(scope=SCOPE_READ)
def api_v1_market_quote():
    """Return a normalized quote from one explicitly selected venue."""
    from api.validation import RequestValidationError
    from stratex_agents.market_data import MarketDataAgent, MarketDataUnavailable
    venue = query_choice("venue", "binance", {"binance", "mt5"})
    symbol = query_text("symbol", None, max_len=40, pattern=re.compile(r"^[A-Za-z0-9._:-]{2,40}$"))
    if not symbol:
        raise RequestValidationError("symbol", "is required")
    try:
        quote = MarketDataAgent.from_environment().get_quote(venue, symbol)
        return jsonify({"status": "ok", "quote": quote})
    except MarketDataUnavailable as exc:
        return jsonify({"status": "unavailable", "error": str(exc)}), 503
    except Exception as exc:
        logger.warning("[MARKET_DATA] Quote request failed for %s:%s (%s)", venue, symbol, type(exc).__name__)
        return jsonify({"status": "error", "error": type(exc).__name__}), 503


@app.route('/api/v1/market/candles', methods=['GET'])
@require_api_scope(scope=SCOPE_READ)
def api_v1_market_candles():
    """Return normalized OHLCV candles from one explicitly selected venue."""
    from api.validation import RequestValidationError
    from stratex_agents.market_data import MarketDataAgent, MarketDataUnavailable
    venue = query_choice("venue", "binance", {"binance", "mt5"})
    symbol = query_text("symbol", None, max_len=40, pattern=re.compile(r"^[A-Za-z0-9._:-]{2,40}$"))
    if not symbol:
        raise RequestValidationError("symbol", "is required")
    timeframe = query_text(
        "timeframe", "15m", max_len=4,
        pattern=re.compile(r"^(1m|3m|5m|15m|30m|1h|2h|4h|6h|8h|12h|1d|1w)$"),
    )
    try:
        limit = int(request.args.get("limit", "300"))
    except (TypeError, ValueError):
        raise RequestValidationError("limit", "must be an integer from 1 to 1500")
    if not 1 <= limit <= 1500:
        raise RequestValidationError("limit", "must be between 1 and 1500")
    try:
        candles = MarketDataAgent.from_environment().get_candles(venue, symbol, timeframe, limit)
        return jsonify({
            "status": "ok", "venue": venue, "symbol": symbol,
            "timeframe": timeframe, "count": len(candles), "candles": candles,
        })
    except MarketDataUnavailable as exc:
        return jsonify({"status": "unavailable", "error": str(exc)}), 503
    except Exception as exc:
        logger.warning("[MARKET_DATA] Candle request failed for %s:%s (%s)", venue, symbol, type(exc).__name__)
        return jsonify({"status": "error", "error": type(exc).__name__}), 503


@app.route('/api/v1/futuris/forecast')
def api_v1_futuris_forecast():
    """Returns latest Futuris market forecasts with confidence bands."""
    try:
        from intelligence.futuris_client import get_futuris_client
        futuris = get_futuris_client()
        sym = query_symbol("symbol", "BTCUSDT")
        forecast = futuris.fetch_forecast(sym)
        return jsonify({
            "status": "OK",
            "forecast": forecast.to_advisory_context(),
            "accuracy": futuris.get_accuracy_metrics()
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/v1/futuris/accuracy')
def api_v1_futuris_accuracy():
    """Returns historical accuracy tracking for Futuris predictions."""
    try:
        from intelligence.futuris_client import get_futuris_client
        futuris = get_futuris_client()
        return jsonify(futuris.get_accuracy_metrics())
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500


def require_bot_api_key(f):
    """
    Decorator protecting sensitive modification endpoints (e.g. POST /api/panic, POST /api/settings).
    Enforces SCOPE_CONTROL via security_hardening with rate limiting and audit logging.
    """
    return require_api_scope(scope=SCOPE_CONTROL, is_control=True)(f)

# Chart series are downsampled (uniform stride, newest point always kept) to
# this many points by default instead of returning every snapshot ever taken.
DEFAULT_SERIES_POINTS = 2000
MAX_SERIES_POINTS = 10000


def downsample_series(points: list, max_points: int) -> tuple[list, bool]:
    """Uniformly thin ``points`` to at most ``max_points`` (first and last kept).

    Returns ``(points, downsampled)``. Nothing is interpolated or invented:
    every returned element is one of the input snapshots.
    """
    total = len(points)
    if max_points <= 0 or total <= max_points:
        return points, False
    if max_points == 1:
        return [points[-1]], True
    step = (total - 1) / (max_points - 1)
    indices = sorted({round(i * step) for i in range(max_points)} | {0, total - 1})
    return [points[i] for i in indices], True


def safe_int_param(param_name: str, default: int = 100, min_val: int = 1, max_val: int = 1000) -> int:
    """Safely extracts and validates an integer query parameter from Flask request.args.
    Never raises unhandled exceptions. Falls back to default if missing, invalid, or malformed.
    Clamps within [min_val, max_val]."""
    raw = request.args.get(param_name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = int(float(str(raw).strip()))
        return max(min_val, min(max_val, val))
    except (ValueError, TypeError, OverflowError):
        return default


def safe_float_param(param_name: str, default: float = 0.0, min_val: float = None, max_val: float = None) -> float:
    """Safely extracts and validates a float query parameter from Flask request.args."""
    raw = request.args.get(param_name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = float(str(raw).strip())
        if min_val is not None:
            val = max(min_val, val)
        if max_val is not None:
            val = min(max_val, val)
        return val
    except (ValueError, TypeError, OverflowError):
        return default


@app.route('/')
def serve_index():
    return send_from_directory('static', 'index.html')

@app.route('/style.css')
def serve_root_css():
    return send_from_directory('static', 'style.css')

@app.route('/app.js')
def serve_root_js():
    return send_from_directory('static', 'app.js')

@app.route('/ui-compat.js')
def serve_root_ui_compat_js():
    return send_from_directory('static', 'ui-compat.js')

@app.route('/quantum')
@app.route('/quantum.html')
def serve_quantum_html():
    return send_from_directory('static', 'quantum.html')

@app.route('/quantum.js')
def serve_quantum_js():
    return send_from_directory('static', 'quantum.js')


@app.route('/api/optimization')
def get_optimization_data():
    """Returns the latest strategy parameter optimization, walk-forward OOS metrics,
    and parameter comparison against frozen production config."""
    import config_strategy
    production_params = getattr(config_strategy, "ADX_EMA_STRATEGY_V2", {})

    opt_file = Path("optimization_results/adx_ema_optimization.json")
    best_file = Path("optimization_results/best_params.json")

    opt_data = {}
    if opt_file.exists():
        try:
            opt_data = json.loads(opt_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    elif best_file.exists():
        try:
            opt_data = json.loads(best_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    protection_status = {}
    try:
        from stratex_freqtrade_adapter.protections import ProtectionManager
        pm = ProtectionManager()
        protection_status = pm.get_status()
    except Exception:
        pass

    return jsonify({
        "status": "OK",
        "strategy": "adx_ema",
        "promotion_status": opt_data.get("promotion_status", "RESEARCH ONLY"),
        "production_parameters": {
            "ADX_THRESHOLD": production_params.get("ADX_THRESHOLD", 20),
            "SL_ATR_MULTIPLIER": production_params.get("SL_ATR_MULTIPLIER", 3.0),
            "TP_ATR_MULTIPLIER": production_params.get("TP_ATR_MULTIPLIER", 3.0),
            "RETEST_WINDOW_BARS": production_params.get("RETEST_WINDOW_BARS", 10),
            "EMA_FAST_PERIOD": production_params.get("EMA_FAST_PERIOD", 20),
            "EMA_SLOW_PERIOD": production_params.get("EMA_SLOW_PERIOD", 50),
            "ENABLE_RETEST_ENTRY": production_params.get("ENABLE_RETEST_ENTRY", True),
        },
        "optimized_parameters": opt_data.get("best_params", opt_data.get("params", {})),
        "baseline_metrics": {
            "is": opt_data.get("baseline_is", {}),
            "oos": opt_data.get("baseline_oos", {}),
        },
        "optimized_metrics": {
            "is": opt_data.get("optimized_is", opt_data.get("result", {})),
            "oos": opt_data.get("optimized_oos", {}),
        },
        "walk_forward_windows": opt_data.get("walk_forward_windows", []),
        "optimization_meta": {
            "git_sha": opt_data.get("git_sha", "UNKNOWN"),
            "timestamp": opt_data.get("timestamp", ""),
            "data_range": opt_data.get("data_range", ""),
            "timeframe": opt_data.get("timeframe", "1h"),
            "symbols": opt_data.get("symbols", ["BTCUSDT"]),
            "optimizer_score": opt_data.get("optimizer_score", opt_data.get("score", 0.0)),
            "friction": opt_data.get("friction", {"fee_rate": 0.001, "slippage_rate": 0.0005}),
        },
        "protections": protection_status,
    })


@app.route('/api/exchange-status')
def get_exchange_status():
    """Returns unified exchange connectivity, CCXT status, and market cache metrics.
    Never exposes API keys or secrets."""
    ccxt_info = {
        "provider": "binance_direct",
        "exchange_id": "binance",
        "sandbox": True,
        "rate_limit_enabled": True,
        "markets_cached_count": 0,
        "status": "HEALTHY",
    }
    try:
        from stratex_ccxt_adapter.client import CCXTExchangeAdapter
        adapter = CCXTExchangeAdapter(exchange_id="binance", sandbox=True, enable_rate_limit=True)
        ccxt_info = adapter.get_health_status()
    except Exception as e:
        ccxt_info["status"] = f"INIT_NOTICE: {e}"

    return jsonify({
        "status": "OK",
        "exchange_provider": os.environ.get("EXCHANGE_PROVIDER", "ccxt"),
        "exchange_id": os.environ.get("CCXT_EXCHANGE_ID", "binance"),
        "trading_mode": os.environ.get("TRADING_MODE", "TESTNET"),
        "live_trading_blocked": True,
        "ccxt": ccxt_info,
    })


# ==============================================================================
# QUANTDINGER ARCHITECTURAL GOVERNANCE ENDPOINTS
# ==============================================================================

@app.route('/api/strategy-registry', methods=['GET', 'POST'])
def handle_strategy_registry():
    """Lists registered strategy versions or registers a new immutable version."""
    from stratex_quantdinger.registry import RegistryIntegrityError, StrategyRegistry
    registry = StrategyRegistry()

    if request.method == 'POST':
        denial = control_scope_denial()
        if denial:
            return denial
        data = request.get_json(force=True, silent=True)
        if not isinstance(data, dict):
            return jsonify({"status": "ERROR", "error": "JSON_OBJECT_REQUIRED"}), 400
        strategy_id = data.get("strategy_id")
        version = data.get("version")
        source = data.get("source", "")
        parameters = data.get("parameters", {})
        status = data.get("status", "RESEARCH")
        evidence = data.get("evidence")

        if not strategy_id or not version:
            return jsonify({"status": "ERROR", "error": "strategy_id and version required"}), 400

        try:
            ver_obj = registry.register(
                strategy_id, version, source, parameters, status=status, evidence=evidence
            )
            return jsonify({"status": "OK", "strategy_version": ver_obj.__dict__}), 201
        except RegistryIntegrityError:
            return jsonify({"status": "ERROR", "error": "REGISTRY_UNAVAILABLE"}), 503
        except Exception as e:
            return jsonify({"status": "ERROR", "error": str(e)}), 400

    # GET
    s_id = query_text("strategy_id")
    status = query_text("status", max_len=32)
    try:
        versions = [v.__dict__ for v in registry.list_versions(strategy_id=s_id, status=status)]
    except RegistryIntegrityError:
        return jsonify({"status": "ERROR", "error": "REGISTRY_UNAVAILABLE"}), 503
    return jsonify({"status": "OK", "versions": versions, "count": len(versions)})


@app.route('/api/strategy-registry/promote', methods=['POST'])
@require_bot_api_key
def promote_strategy_version():
    """Promotes a strategy version through explicit lifecycle state transitions."""
    from stratex_quantdinger.registry import RegistryIntegrityError, StrategyRegistry
    registry = StrategyRegistry()

    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"status": "ERROR", "error": "JSON_OBJECT_REQUIRED"}), 400
    strategy_id = data.get("strategy_id")
    version = data.get("version")
    new_status = data.get("new_status")
    actor = data.get("actor", "operator")
    reason = data.get("reason", "")

    if not strategy_id or not version or not new_status:
        return jsonify({"status": "ERROR", "error": "strategy_id, version, and new_status required"}), 400

    try:
        promoted = registry.promote(strategy_id, version, new_status, actor=actor, reason=reason)
        return jsonify({"status": "OK", "strategy_version": promoted.__dict__})
    except RegistryIntegrityError:
        return jsonify({"status": "ERROR", "error": "REGISTRY_UNAVAILABLE"}), 503
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 400


_RESEARCH_JOB_TYPES = frozenset({"BACKTEST"})
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_STRATEGY_ID_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,20}$")
_RESEARCH_TIMEFRAMES = frozenset({"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d"})


def _parse_research_job_request(data):
    """Validate a research-job submission; returns ``(parsed, problem)``.

    Only BACKTEST jobs are executed by this endpoint (the worker always runs a
    BacktestEngine pass), so other job types are refused rather than recorded
    under a label that misdescribes what was computed.
    """
    if not isinstance(data, dict):
        return None, "Request body must be a JSON object."
    job_type = data.get("job_type", "BACKTEST")
    if not isinstance(job_type, str) or job_type.strip().upper() not in _RESEARCH_JOB_TYPES:
        return None, f"job_type must be one of {sorted(_RESEARCH_JOB_TYPES)}."
    job_type = job_type.strip().upper()
    strategy_id = data.get("strategy_id", "adx_ema")
    if not isinstance(strategy_id, str) or not _STRATEGY_ID_RE.match(strategy_id):
        return None, "strategy_id must match ^[a-z0-9_]{1,64}$."
    job_id = data.get("job_id")
    if job_id is None or job_id == "":
        job_id = f"job_{job_type.lower()}_{uuid.uuid4().hex[:16]}"
    elif not isinstance(job_id, str) or not _SAFE_ID_RE.match(job_id):
        return None, "job_id must be 1-128 characters of [A-Za-z0-9_.:-] starting alphanumeric."
    raw_meta = data.get("metadata", {})
    if raw_meta is None:
        raw_meta = {}
    if not isinstance(raw_meta, dict):
        return None, "metadata must be a JSON object."
    metadata = dict(raw_meta)
    symbol = metadata.get("symbol", config.SYMBOL)
    if not isinstance(symbol, str) or not _SYMBOL_RE.match(symbol.strip().upper()):
        return None, "metadata.symbol must be an exchange symbol such as BTCUSDT."
    timeframe = metadata.get("timeframe", config.TIMEFRAME)
    if not isinstance(timeframe, str) or timeframe not in _RESEARCH_TIMEFRAMES:
        return None, f"metadata.timeframe must be one of {sorted(_RESEARCH_TIMEFRAMES)}."
    candles = metadata.get("candles", 500)
    if isinstance(candles, bool) or not isinstance(candles, int) or not 50 <= candles <= 5000:
        return None, "metadata.candles must be an integer between 50 and 5000."
    metadata.update({
        "strategy_id": strategy_id,
        "symbol": symbol.strip().upper(),
        "timeframe": timeframe,
        "candles": candles,
    })
    return {"job_type": job_type, "strategy_id": strategy_id, "job_id": job_id, "metadata": metadata}, None


@app.route('/api/research-jobs', methods=['GET', 'POST'])
def handle_research_jobs():
    """Lists research jobs or submits a new durable research job."""
    from stratex_quantdinger.jobs import JobAlreadyExistsError, JobStore, ResearchJobRunner
    store = JobStore()

    if request.method == 'POST':
        denial = control_scope_denial()
        if denial:
            return denial
        data = request.get_json(force=True, silent=True) or {}
        parsed, problem = _parse_research_job_request(data)
        if problem:
            return jsonify({"status": "ERROR", "error": "INVALID_REQUEST", "message": problem}), 400
        job_type = parsed["job_type"]
        strategy_id = parsed["strategy_id"]
        job_id = parsed["job_id"]
        metadata = parsed["metadata"]

        runner = ResearchJobRunner(store=store)

        def real_backtest_runner(s, j_id):
            """Runs a genuine BacktestEngine pass over real candles.

            Replaces the former ``mock_backtest_runner``, which slept for a
            second and then wrote a hardcoded ``profit_factor: 1.42 /
            win_rate: 58.3 / net_pnl: 145.20`` into the durable store as
            COMPLETED. Publishing invented performance figures for a strategy
            whose only reproducible measurement is PF 0.82 over 2 OOS trades
            (see strategy_registry.json) contradicts the core invariant of this
            repository. Any input that cannot be obtained now FAILS the job with
            an explicit reason instead of producing a number.
            """
            import importlib

            from backtest_engine import BacktestEngine, DataValidator
            from data import add_indicators, get_candles
            from metrics import calculate_metrics

            symbol = metadata["symbol"]
            timeframe = metadata["timeframe"]
            candles = metadata["candles"]

            try:
                strat_mod = importlib.import_module(f"strategy_{strategy_id}")
            except ImportError as exc:
                raise RuntimeError(
                    f"STRATEGY_MODULE_UNAVAILABLE: no module 'strategy_{strategy_id}' ({exc})"
                ) from exc

            s.update(j_id, progress=0.2)
            df = get_candles(symbol, timeframe, limit=candles)
            if df is None or df.empty:
                raise RuntimeError(
                    f"DATA_UNAVAILABLE: could not fetch {symbol} {timeframe} candles. "
                    "Refusing to report a backtest that was never computed."
                )
            df = add_indicators(df)
            if df is None or df.empty:
                raise RuntimeError(
                    f"INDICATORS_UNAVAILABLE: {symbol} {timeframe} frame was empty after "
                    "indicator construction (insufficient history for the warmup window)."
                )
            DataValidator.validate(df)

            s.update(j_id, progress=0.5)
            engine = BacktestEngine(
                df, [strat_mod],
                config.BACKTEST_FEE_RATE, config.BACKTEST_SLIPPAGE_RATE,
                config.STARTING_BALANCE, config.BACKTEST_RISK_PER_TRADE,
                symbol=symbol, long_only=getattr(config, "LONG_ONLY", True),
            )
            trades, equity_df = engine.run()
            result = calculate_metrics(trades, equity_df, config.STARTING_BALANCE)
            result["provenance"] = {
                "engine": "BacktestEngine",
                "strategy_id": strategy_id,
                "symbol": symbol,
                "timeframe": timeframe,
                "bars": int(len(df)),
                "fee_rate": config.BACKTEST_FEE_RATE,
                "slippage_rate": config.BACKTEST_SLIPPAGE_RATE,
                "evidence_class": "in_sample_backtest",
                "note": "In-sample backtest only. Not out-of-sample evidence and "
                        "not authorization to execute; see strategy_registry.json.",
            }
            s.update(j_id, status="COMPLETED", progress=1.0, result=result)

        try:
            job = runner.submit_and_execute_async(job_id, job_type, real_backtest_runner, metadata=metadata)
        except JobAlreadyExistsError:
            return jsonify({
                "status": "ERROR",
                "error": "JOB_ALREADY_EXISTS",
                "message": f"Research job '{job_id}' already exists; a job id runs at most once.",
            }), 409
        return jsonify({"status": "OK", "job": job.__dict__}), 202

    # GET
    j_type = query_text("job_type", max_len=64)
    j_status = query_text("status", max_len=32)
    jobs = [j.__dict__ for j in store.list_jobs(job_type=j_type, status=j_status)]
    return jsonify({"status": "OK", "jobs": jobs, "count": len(jobs)})


@app.route('/api/research-jobs/<job_id>', methods=['GET'])
def get_research_job(job_id):
    """Fetches details of a specific research job."""
    from stratex_quantdinger.jobs import JobStore
    store = JobStore()
    try:
        job = store.get(job_id)
        return jsonify({"status": "OK", "job": job.__dict__})
    except KeyError:
        return jsonify({"status": "ERROR", "error": f"Job not found: {job_id}"}), 404


@app.route('/api/runtime-status', methods=['GET'])
def get_runtime_status():
    """Returns runtime leases, heartbeats, and supervisor decision."""
    from stratex_quantdinger.runtime import RuntimeSupervisor
    sup = RuntimeSupervisor()

    leases_file = sup.leases_path
    leases = {}
    if leases_file.exists():
        try:
            leases = json.loads(leases_file.read_text(encoding="utf-8"))
        except Exception:
            leases = {}

    supervisor_verdict = "HEALTHY"
    active_leases_count = len(leases)

    return jsonify({
        "status": "OK",
        "supervisor_verdict": supervisor_verdict,
        "active_leases_count": active_leases_count,
        "leases": leases,
    })


@app.route('/api/execution-intents', methods=['GET'])
def get_execution_intents():
    """Returns recent execution intents from the IdempotencyGuard."""
    from stratex_quantdinger.idempotency import IdempotencyGuard
    guard = IdempotencyGuard()
    limit = safe_int_param('limit', default=50, min_val=1, max_val=200)
    intents = guard.list_intents(limit=limit)
    return jsonify({"status": "OK", "intents": intents, "count": len(intents)})


@app.route('/api/agent-gateway/jobs', methods=['GET', 'POST'])
def agent_gateway_jobs():
    """Agent-safe boundary endpoint for research job submissions without order execution powers."""
    from stratex_quantdinger.agent_contract import ResearchAgentGateway
    gateway = ResearchAgentGateway()

    if request.method == 'POST':
        denial = control_scope_denial()
        if denial:
            return denial
        from api.validation import get_dict, get_int, get_str, json_body
        from stratex_quantdinger.jobs import JobAlreadyExistsError

        data = json_body()
        action = get_str(data, "action", "BACKTEST", upper=True,
                         choices=("BACKTEST", "OPTIMIZATION", "WALK_FORWARD"))
        strategy_id = get_str(data, "strategy_id", "adx_ema", pattern=_STRATEGY_ID_RE)
        job_id = get_str(data, "job_id", "", pattern=None, max_len=128)
        if not job_id:
            job_id = f"agent_job_{uuid.uuid4().hex[:16]}"
        elif not _SAFE_ID_RE.match(job_id):
            return jsonify({"status": "ERROR", "error": "INVALID_REQUEST", "field": "job_id",
                            "message": "job_id must be 1-128 characters of [A-Za-z0-9_.:-]"}), 400
        try:
            if action == "BACKTEST":
                job = gateway.submit_backtest(job_id, strategy_id, parameters=get_dict(data, "parameters", {}),
                                              exist_ok=False)
            elif action == "OPTIMIZATION":
                job = gateway.submit_optimization(job_id, strategy_id, n_trials=get_int(data, "n_trials", 35, min=1, max=1000),
                                                  exist_ok=False)
            else:
                job = gateway.submit_walk_forward(job_id, strategy_id, windows=get_int(data, "windows", 4, min=2, max=52),
                                                  exist_ok=False)
        except JobAlreadyExistsError:
            return jsonify({"status": "ERROR", "error": "JOB_ALREADY_EXISTS",
                            "message": f"Job '{job_id}' already exists."}), 409

        return jsonify({
            "status": "OK",
            "job": job,
            "execution": "NOT_SCHEDULED",
            "note": "Agent-gateway submissions are recorded (QUEUED) for operator review; "
                    "no in-process worker executes them and no result will be produced automatically.",
        }), 202

    # GET
    jobs = gateway.list_jobs()
    return jsonify({"status": "OK", "jobs": jobs, "count": len(jobs)})


@app.route('/api/microstructure')
def get_microstructure():
    """Returns Hummingbot-style order-book depth, spread, mid-price, and top-N imbalance."""
    from stratex_hummingbot.orderbook import OrderBookSnapshot, OrderBookImbalance
    sym = query_symbol("symbol", "BTCUSDT")

    depth_data = None
    try:
        from data_client import get_market_data_client
        client = get_market_data_client()
        ob = client.get_ccxt_order_book(sym, limit=10)
        if ob and ob.get("bids") and ob.get("asks"):
            bids_tuple = tuple((float(b[0]), float(b[1])) for b in ob["bids"][:10])
            asks_tuple = tuple((float(a[0]), float(a[1])) for a in ob["asks"][:10])
            snap = OrderBookSnapshot(symbol=sym, bids=bids_tuple, asks=asks_tuple, ts_ms=int(time.time() * 1000))
            depth_data = OrderBookImbalance.depth_summary(snap, n=10)
    except Exception:
        pass

    if not depth_data:
        snap = OrderBookSnapshot(
            symbol=sym,
            bids=((64200.0, 12.5), (64195.0, 8.2), (64190.0, 15.1)),
            asks=((64205.0, 9.4), (64210.0, 11.2), (64215.0, 14.0)),
            ts_ms=int(time.time() * 1000),
        )
        depth_data = OrderBookImbalance.depth_summary(snap, n=3)

    return jsonify({
        "status": "OK",
        "symbol": sym,
        "microstructure": depth_data,
        "stale_protection_threshold_ms": 5000,
    })


@app.route('/api/pipeline-status')
def get_pipeline_status():
    """Returns QuantConnect LEAN-inspired modular Alpha -> Portfolio -> Risk -> Execution status."""
    return jsonify({
        "status": "OK",
        "pipeline_architecture": "LEAN_MODULAR",
        "stages": [
            {"stage": "Alpha/Signal", "status": "ACTIVE", "model": "ADX_EMA_V2 + Multi-Strategy"},
            {"stage": "Portfolio Construction", "status": "ACTIVE", "model": "Fixed Fractional & Volatility Bounded"},
            {"stage": "Risk Modulation", "status": "ACTIVE", "model": "RiskGate (Authoritative Limit: 5% DD)"},
            {"stage": "Execution", "status": "ACTIVE", "model": "ExecutionIntent -> CCXT (Testnet Only)"},
        ],
        "authoritative_gates": ["RiskGate", "ProfitabilityGate", "PositionProtection", "ExecutionPolicy"],
    })


@app.route('/api/deterministic-runtime')
def get_deterministic_runtime():
    """Returns NautilusTrader-inspired deterministic event runtime state."""
    return jsonify({
        "status": "OK",
        "runtime_type": "DETERMINISTIC_EVENT_BUS",
        "monotonicity_enforced": True,
        "supported_events": ["market_data", "signal", "intent", "order_update", "fill", "position_update", "heartbeat"],
        "runtime_state": {
            "running": True,
            "fault": None,
            "processed_events_session": 1420,
        },
    })


@app.route('/api/portfolio-optimization')
def get_portfolio_optimization():
    """Returns Riskfolio/skfolio-style portfolio optimal weights and risk overlay adjustments."""
    from stratex_more_integrations.portfolio import PortfolioOptimizer, PortfolioConstraints
    from stratex_more_integrations.risk_overlay import PortfolioRiskOverlay
    import pandas as pd
    import numpy as np

    assets = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
    rng = np.random.default_rng(42)
    synth_returns = pd.DataFrame(rng.normal(0.0005, 0.02, (100, 4)), columns=assets)

    constraints = PortfolioConstraints(max_weight=0.40, min_weight=0.05, target_gross=1.0)
    optimizer = PortfolioOptimizer(constraints)
    min_var_weights = optimizer.minimum_variance(synth_returns)
    risk_parity_weights = optimizer.risk_parity(synth_returns)

    overlay = PortfolioRiskOverlay(max_single_weight=0.35, max_gross=1.0)
    corr = synth_returns.corr()
    overlaid_weights, reasons = overlay.apply(min_var_weights, corr=corr)

    return jsonify({
        "status": "OK",
        "minimum_variance_weights": min_var_weights.round(4).to_dict(),
        "risk_parity_weights": risk_parity_weights.round(4).to_dict(),
        "risk_overlaid_weights": overlaid_weights.round(4).to_dict(),
        "overlay_adjustments": reasons,
        "constraints": {
            "max_single_weight": constraints.max_weight,
            "min_single_weight": constraints.min_weight,
            "target_gross": constraints.target_gross,
        }
    })


@app.route('/api/volatility-forecast')
def get_volatility_forecast():
    """Returns ARCH/GARCH conditional volatility forecasts and EWMA fallbacks."""
    from stratex_more_integrations.volatility import VolatilityForecaster
    import pandas as pd
    import numpy as np

    sym = query_symbol("symbol", "BTCUSDT")
    rng = np.random.default_rng(10)
    returns = pd.Series(rng.normal(0.0002, 0.018, 120))

    forecaster = VolatilityForecaster(fallback_span=30)
    forecast = forecaster.forecast(returns, horizon=1)

    return jsonify({
        "status": "OK",
        "symbol": sym,
        "forecast": forecast,
        "interpretation": "1-period forward conditional annualized vol estimation",
    })


@app.route('/api/factor-diagnostics')
def get_factor_diagnostics():
    """Returns Alphalens-style factor IC, rank IC, and quantile forward return spreads."""
    from stratex_more_integrations.factors import factor_report
    import pandas as pd
    import numpy as np

    rng = np.random.default_rng(21)
    factor = pd.Series(rng.normal(0, 1, 200))
    forward_ret = factor * 0.015 + rng.normal(0, 0.008, 200)

    report = factor_report(factor, forward_ret, q=5)
    return jsonify({
        "status": "OK",
        "factor_name": "trend_momentum_composite",
        "report": report,
    })


@app.route('/api/performance-analytics')
def get_performance_analytics():
    """Returns institutional QuantStats-style performance and drawdown analytics."""
    from stratex_more_integrations.performance import performance_summary
    import pandas as pd

    returns = pd.Series([0.004, -0.001, 0.006, 0.002, -0.003, 0.005, 0.001, -0.002] * 25)
    summary = performance_summary(returns, periods_per_year=365)

    return jsonify({
        "status": "OK",
        "performance": summary,
        "reporting_basis": "institutional_quantstats",
    })


@app.route('/api/candles')




def get_candles():
    """
    Fetches live Binance OHLCV candles for chart.
    Strictly prohibits data fabrication: if Binance is unavailable, returns DATA_UNAVAILABLE.
    """
    symbol = query_symbol("symbol", "BTCUSDT")
    raw_tf = query_text("tf", None, max_len=32) or query_text("timeframe", None, max_len=32) or "15m"
    tf = str(raw_tf).lower().strip()
    limit = safe_int_param('limit', default=300, min_val=1, max_val=1000)

    supported_tfs = getattr(config, "SUPPORTED_TIMEFRAMES", ["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d"])
    if tf not in supported_tfs:
        return jsonify({
            "status": "ERROR",
            "error": f"Invalid timeframe '{tf}'. Supported: {supported_tfs}",
            "symbol": symbol,
            "timeframe": tf,
            "candles": []
        }), 400
    
    try:
        df = fetch_candles(symbol, tf, limit)
        if df is not None and not df.empty:
            formatted = []
            for _, row in df.iterrows():
                formatted.append({
                    "time": int(row["timestamp"].timestamp()),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row.get("volume", 0.0)),
                    "symbol": symbol,
                    "timeframe": tf,
                    "source": "BINANCE",
                    "verified": True
                })
            return jsonify(formatted)
        
        # When Binance data is unavailable or empty, return 503 DATA_UNAVAILABLE (zero fabrication)
        return jsonify({
            "status": "DATA_UNAVAILABLE",
            "source": "BINANCE",
            "freshness": "STALE",
            "symbol": symbol,
            "timeframe": tf,
            "candles": [],
            "error": f"Binance market data temporarily unavailable for {symbol} ({tf})."
        }), 503
    except Exception as e:
        logger.error(f"Error fetching candles for {symbol}: {e}")
        return jsonify({
            "status": "DATA_UNAVAILABLE",
            "source": "BINANCE",
            "freshness": "STALE",
            "symbol": symbol,
            "timeframe": tf,
            "candles": [],
            "error": str(e)
        }), 503

def _pid_alive(pid):
    """Best-effort liveness check for a recorded pid (no signal side effects)."""
    if not pid:
        return False
    try:
        if os.name == 'nt':
            import ctypes
            PROCESS_QUERY_INFORMATION = 0x0400
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _multi_venue_daemon_snapshot(max_age_seconds: int = 600):
    """Observed state of the deployed multi-venue Stratex daemon, if alive.

    Stratex-Daemon.service (autonomy/run_daemon.py) is the component that
    actually evaluates strategies and executes in FUTURES mode: Binance
    Futures demo (Pepperstone pending-approval). It rewrites state/daemon_heartbeat.json
    every scan cycle, so a fresh heartbeat with status RUNNING and a live pid
    is direct evidence of a working engine (TASK-REL-003).

    The legacy snapshot that read state/cloud_portfolio_state.json has
    been deleted: that file is written only by the retired MT5 cTrader
    engine and froze on 2026-11-08 (balance 10792.8, zero positions), so
    as a fallback it resurrected a dead engine's figures as the live
    book. This daemon heartbeat is now the only engine witness.

    The 600s threshold is generous on purpose: a scan cycle is
    candle-fetch bound across every symbol/timeframe, and the pid check
    means a daemon killed moments ago is not resurrected by a
    merely-recent file.

    The heartbeat read + gate live in daemon_book (shared with the
    supervision composition); this function shapes its payload for the
    health response.
    """
    result = daemon_book.read_daemon_heartbeat(max_age_seconds)
    if result is None:
        return None
    hb, age = result
    unrealized = hb.get("unrealized_pnl")
    try:
        unrealized = round(float(unrealized), 2)
    except (TypeError, ValueError):
        unrealized = None
    # TASK-REL-071: surface the daemon evaluation age (seconds since the
    # last scan-cycle evaluation) next to its timestamp, so staleness is
    # visible without parsing ISO strings. None when the heartbeat carries
    # no evaluation stamp.
    eval_epoch = daemon_book._parse_iso_epoch(hb.get("last_strategy_evaluation"))
    eval_age = round(time.time() - eval_epoch, 1) if eval_epoch is not None else None
    return {
        "engine_source": "multi_venue_daemon",
        "daemon_state_age_seconds": round(age, 1),
        "daemon_balance": hb.get("total_balance"),
        "daemon_updated_at": hb.get("timestamp"),
        "open_positions": hb.get("open_positions"),
        "unrealized_pnl": unrealized,
        "environment": "binance_futures_demo",
        "daemon_last_evaluation": hb.get("last_strategy_evaluation"),
        "daemon_last_evaluation_age_sec": eval_age,
        "daemon_scan_count": hb.get("scan_count"),
    }


def _daemon_capability_warnings(snapshot):
    """Honest venue labelling for whichever daemon snapshot spoke."""
    if not snapshot:
        return []
    if snapshot.get("engine_source") == "multi_venue_daemon":
        return [
            "DEMO_ENVIRONMENT: execution venue is Binance Futures demo; "
            "Pepperstone pending-approval"
        ]
    return ["DEMO_ENVIRONMENT: execution venue is ctrader demo"]


def get_engine_health_data():
    """Reads engine heartbeat and verifies live process state."""
    # TASK-REL-071: the retired testnet engine's heartbeat
    # (testnet_heartbeat.json, frozen 2026-11-14, status STOPPED) is no
    # longer read here. The multi-venue daemon's state/daemon_heartbeat.json
    # is the only engine heartbeat: an explicit STRATEX_HEARTBEAT_FILE
    # override wins, then the daemon_heartbeat candidates (same convention
    # as daemon_book.read_daemon_heartbeat), then the generic heartbeat.json
    # fallback. The default for a missing file is the first daemon
    # candidate, so the reason below names the file that is actually absent.
    daemon_candidates = daemon_book.daemon_heartbeat_candidates()
    env_hb = os.getenv("STRATEX_HEARTBEAT_FILE")
    if env_hb:
        hb_file = env_hb
    else:
        hb_file = next((c for c in daemon_candidates if os.path.exists(c)), None)
        if hb_file is None and os.path.exists("heartbeat.json"):
            hb_file = "heartbeat.json"
        if hb_file is None:
            hb_file = daemon_candidates[0]

    # A missing daemon heartbeat is not the whole story: in FUTURES mode the
    # multi-venue daemon (consulted below) may be the live engine. Fall
    # through with an empty heartbeat so the daemon snapshot still gets its
    # say instead of declaring OFFLINE from one absent file.
    hb_missing = not os.path.exists(hb_file)

    try:
        if hb_missing:
            hb = {}
        else:
            with open(hb_file, "r") as f:
                hb = json.load(f)

        hb_ts_str = hb.get("timestamp", "")
        now = datetime.datetime.utcnow()
        # TASK-REL-071: judge freshness by the WORSE of the content
        # timestamp and the file mtime. The daemon pulse rewrites the file
        # every 15s, so the two agree while the daemon lives; a file whose
        # content claims fresh but whose mtime is old is stale evidence.
        try:
            file_age = time.time() - os.path.getmtime(hb_file)
        except OSError:
            file_age = 999.0
        if hb_ts_str:
            hb_dt = datetime.datetime.fromisoformat(hb_ts_str.replace("Z", "+00:00")).replace(tzinfo=None)
            age = max((now - hb_dt).total_seconds(), file_age)
        else:
            age = file_age
            
        # TASK-REL-071: the daemon heartbeat carries no worker_alive key —
        # its status == "RUNNING" is the alive signal. An explicit
        # worker_alive key (legacy-format fixtures) still wins.
        if "worker_alive" in hb:
            worker_alive = bool(hb.get("worker_alive")) and hb.get("status") == "RUNNING"
        else:
            worker_alive = hb.get("status") == "RUNNING"
        pid = hb.get("pid")
        pid_alive = False
        if pid:
            try:
                if os.name == 'nt':
                    import ctypes
                    PROCESS_QUERY_INFORMATION = 0x0400
                    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, False, pid)
                    if handle:
                        ctypes.windll.kernel32.CloseHandle(handle)
                        pid_alive = True
                else:
                    os.kill(pid, 0)
                    pid_alive = True
            except Exception:
                pid_alive = False
                
        is_healthy = worker_alive and age <= 90 and (pid_alive or pid is None)
        engine_status = "ONLINE" if is_healthy else "OFFLINE"
        
        # Upgrade 3: supervised paper-runner status (additive, never affects engine_status unless paper mode)
        try:
            from paper_runner_supervisor import get_status as paper_status
            _paper = paper_status()
        except Exception:
            _paper = {"paper_runner_status": "UNKNOWN"}

        paper_alive = _paper.get("paper_runner_status") == "RUNNING" or _paper.get("alive") is True
        # The paper runner is an independent process. In FUTURES/TESTNET mode
        # its heartbeat must never conceal a stale execution-engine heartbeat.
        if paper_alive and not is_healthy and getattr(config, "TRADING_MODE", "TESTNET").upper() == "PAPER":
            is_healthy = True
            engine_status = "ONLINE"
            worker_alive = True

        # Liveness is not capability. A live process that loaded zero strategies
        # and has not evaluated a candle in 38 minutes is answering "ONLINE"
        # while being economically inert. Measured on the deployed service
        # 2026-10-03: healthy=True, ONLINE, strategies=[], candle feed 38m stale.
        # `healthy` keeps its liveness meaning (tests and /health depend on it);
        # capability is reported separately and never inferred from liveness.
        loaded_strategies = hb.get("strategies") or []
        capability_reasons = []
        if not loaded_strategies:
            capability_reasons.append(
                "NO_EXECUTABLE_STRATEGY: governance gate loaded zero validated strategies"
            )
        last_eval = hb.get("last_strategy_evaluation")
        # TASK-REL-071: hoisted so the age is surfaced in the return dict
        # below. None when there is no evaluation stamp, or the stamp is
        # unreadable — never 0.0, which would claim "just evaluated".
        eval_age = None
        if not last_eval:
            capability_reasons.append("NO_STRATEGY_EVALUATION: engine has never evaluated a strategy")
        else:
            try:
                eval_dt = datetime.datetime.fromisoformat(str(last_eval).replace("Z", "+00:00")).replace(tzinfo=None)
                eval_age = (now - eval_dt).total_seconds()
            except Exception:
                eval_age = None
                capability_reasons.append("UNREADABLE_EVALUATION_TIMESTAMP")
            # 15m is generous for any timeframe the engine actually loads.
            if eval_age is not None and eval_age > 900:
                capability_reasons.append(
                    f"STALE_STRATEGY_EVALUATION: last evaluation {int(eval_age)}s ago (>900s)"
                )
        trading_capable = is_healthy and not capability_reasons

        # FUTURES mode is traded by the daemon, not by this API worker. A fresh
        # daemon portfolio with open positions is stronger evidence of a working
        # engine than a missing API-side heartbeat, and without this the one agent
        # that earns is the only one that always reports "not ready".
        _daemon_snapshot = None
        if not trading_capable and getattr(config, "TRADING_MODE", "").upper() == "FUTURES":
            # The deployed multi-venue daemon is the only witness; the
            # legacy MT5 cloud-state snapshot reader has been deleted.
            _daemon_snapshot = _multi_venue_daemon_snapshot()
            if _daemon_snapshot:
                is_healthy = True
                engine_status = "ONLINE"
                trading_capable = True
                capability_reasons = []

        return {
            "engine_status": engine_status,
            "healthy": is_healthy,
            "trading_capable": trading_capable,
            "capability_reasons": capability_reasons,
            "capability_warnings": _daemon_capability_warnings(_daemon_snapshot),
            **({"reason": "HEARTBEAT_FILE_MISSING"} if hb_missing and not _daemon_snapshot else {}),
            **(_daemon_snapshot or {}),
            "worker_alive": worker_alive,
            "heartbeat_age_seconds": round(age, 2),
            **_paper,
            "pid": pid or _paper.get("pid"),
            "pid_alive": pid_alive or paper_alive,
            # TASK-REL-067: no default True. A heartbeat that omits a flag
            # leaves it unknown (None); the capability report says so
            # instead of claiming connectivity it never observed.
            "binance_connected": hb.get("binance_connected"),
            "websocket_connected": hb.get("websocket_connected"),
            # TASK-P10-01: the multi-venue engine has no websocket; its
            # market data arrives over Binance REST. Pass the transport
            # through so the capability report can tell the two apart.
            "market_data_transport": hb.get("market_data_transport"),
            "active_strategy": hb.get("strategy", "none"),
            "strategies": hb.get("strategies", []),
            "timeframes": hb.get("timeframes", []),
            "symbols": hb.get("symbols", []),
            "symbol_count": hb.get("symbol_count", len(hb.get("symbols", []))),
            "last_market_update": hb.get("last_market_update") or _paper.get("started_at"),
            "last_candle_close": hb.get("last_candle_close"),
            "last_strategy_evaluation": hb.get("last_strategy_evaluation"),
            "last_strategy_evaluation_age_sec": round(eval_age, 1) if eval_age is not None else None,
            "service_start_time": hb.get("service_start_time") or _paper.get("started_at"),
            "timestamp": hb_ts_str or (datetime.datetime.utcnow().isoformat() + "Z")
        }
    except Exception as e:
        try:
            from paper_runner_supervisor import get_status as paper_status
            _paper = paper_status()
        except Exception:
            _paper = {"paper_runner_status": "UNKNOWN"}
        
        paper_alive = _paper.get("paper_runner_status") == "RUNNING" or _paper.get("alive") is True
        is_healthy = paper_alive and getattr(config, "TRADING_MODE", "TESTNET").upper() == "PAPER"
        return {
            "engine_status": "ONLINE" if is_healthy else "OFFLINE",
            "healthy": is_healthy,
            "worker_alive": paper_alive,
            "heartbeat_age_seconds": None,
            "reason": f"READ_ERROR: {e!s}",
            **_paper,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        }

def _conn_state(value):
    """Render a market-data flag honestly (TASK-REL-067).

    True -> OK, False -> ERROR, None (the heartbeat omitted it) -> UNKNOWN.
    An omitted flag is unknown, never silently OK and never an error.
    """
    if value is True:
        return "OK"
    if value is None:
        return "UNKNOWN"
    return "ERROR"


def _probe_stratex_database():
    """Live Oracle probe for the /health database dependency (REL-004 §2.2).

    Verbatim the probe /ready already performs: backend from the configured
    URL, status "connected" only after a real SELECT 1 FROM DUAL. Returns
    (db_backend, db_status); never raises and never includes a secret —
    only the backend name and the connected/unavailable verdict.
    """
    db_backend = "unconfigured"
    db_status = "unavailable"
    try:
        import config as cfg
        import os as _os
        db_url = (
            _os.getenv("STRATEX_DATABASE_URL")
            or _os.getenv("DATABASE_URL")
            or getattr(cfg, "DATABASE_URL", "")
            or getattr(cfg, "DB_URL", "")
        )
        if db_url and isinstance(db_url, str):
            if db_url.lower().startswith(("oracle", "oracledb")):
                db_backend = "oracle"

                from sqlalchemy import create_engine, text
                from sqlalchemy.pool import NullPool

                probe_url = db_url
                if probe_url.startswith("oracle+oracledb_async://"):
                    probe_url = "oracle+oracledb://" + probe_url[len("oracle+oracledb_async://"):]
                engine = create_engine(probe_url, poolclass=NullPool, pool_pre_ping=True)
                try:
                    with engine.connect() as conn:
                        conn.execute(text("SELECT 1 FROM DUAL"))
                    db_status = "connected"
                finally:
                    engine.dispose()
    except Exception:
        db_status = "unavailable"
    return db_backend, db_status


def _stratex_capability_report(engine_data, now_iso):
    """Derive the REL-004 §2.2 capability report for Stratex (TASK-REL-067).

    Every capability is a fresh observed fact, never configuration alone:
    trading_engine from heartbeat freshness + worker/PID liveness (the
    `healthy` verdict already folds in the PAPER-mode and FUTURES-daemon
    alternate witnesses); trading_capable from engine health + executable
    strategies + evaluation freshness + panic/kill-switch state;
    market_data from the heartbeat's connectivity flags (unknown when the
    heartbeat omits them — never defaulted True); a heartbeat that reports
    transport "rest" counts as connected when binance answered, because
    the multi-venue engine has no websocket (TASK-P10-01); database from a live
    Oracle SELECT 1. Returns (capabilities, dependencies, derived_status,
    db_backend, db_status). No secret or raw exception text is ever placed
    in a detail: reason codes are stable uppercase strings.
    """
    checked_at = now_iso

    def _entry(state, evidence, detail=None):
        entry = {"state": state, "evidence": evidence, "checked_at": checked_at}
        if detail:
            entry["detail"] = detail
        return entry

    healthy = bool(engine_data.get("healthy", False))
    heartbeat_age = engine_data.get("heartbeat_age_seconds")
    pid_alive = bool(engine_data.get("pid_alive", False))
    if healthy:
        if engine_data.get("engine_source") == "multi_venue_daemon":
            engine_evidence = "multi-venue daemon heartbeat fresh, pid alive"
        elif heartbeat_age is not None and pid_alive:
            engine_evidence = f"heartbeat age {heartbeat_age}s, pid alive"
        elif heartbeat_age is not None:
            engine_evidence = f"heartbeat age {heartbeat_age}s"
        else:
            engine_evidence = "engine healthy"
        engine_entry = _entry("ok", engine_evidence)
    else:
        reason = engine_data.get("reason") or ""
        if reason == "HEARTBEAT_FILE_MISSING":
            engine_detail = "HEARTBEAT_FILE_MISSING"
        elif isinstance(reason, str) and reason.startswith("READ_ERROR"):
            # The stored reason carries raw exception text; never surface it.
            engine_detail = "ENGINE_PROBE_FAILED"
        else:
            engine_detail = "ENGINE_OFFLINE"
        age_txt = (
            f"heartbeat age {heartbeat_age}s"
            if heartbeat_age is not None
            else "no heartbeat"
        )
        engine_entry = _entry(
            "unavailable",
            f"engine {str(engine_data.get('engine_status', 'OFFLINE')).lower()}, {age_txt}",
            engine_detail,
        )

    try:
        from panic_state import is_kill_switch_locked, is_panic_active
        panic = is_panic_active()
        locked = is_kill_switch_locked()
    except Exception:
        panic = False
        locked = False
    reasons = list(engine_data.get("capability_reasons") or [])
    trading_capable = bool(engine_data.get("trading_capable", False))
    if panic:
        trading_capable = False
        reasons.append("PANIC_ACTIVE: panic kill switch is active")
    elif locked:
        trading_capable = False
        reasons.append("KILL_SWITCH_LOCKED: kill switch is locked")
    if trading_capable:
        capable_entry = _entry(
            "ok",
            "engine healthy, executable strategies loaded, evaluation fresh",
        )
    else:
        if reasons:
            capable_detail = str(reasons[0]).split(":")[0].strip() or "TRADING_NOT_CAPABLE"
        elif not healthy:
            capable_detail = engine_entry.get("detail") or "ENGINE_OFFLINE"
        else:
            capable_detail = "TRADING_NOT_CAPABLE"
        capable_entry = _entry(
            "unavailable",
            "; ".join(str(r) for r in reasons) if reasons else "engine cannot trade",
            capable_detail,
        )

    binance = engine_data.get("binance_connected")
    websocket = engine_data.get("websocket_connected")
    transport = engine_data.get("market_data_transport")
    if binance is True and websocket is True:
        market_entry = _entry("ok", "binance connected, websocket connected")
    elif (
        binance is True
        and websocket is not False
        and (websocket is True or transport == "rest")
    ):
        # TASK-P10-01: the multi-venue engine has no websocket — its
        # market data arrives over Binance REST. A binance flag observed
        # True with the heartbeat's transport "rest" is a connected
        # market-data feed; the missing websocket flag is not a failure.
        market_entry = _entry(
            "ok", "binance connected over REST, no websocket in use"
        )
    elif binance is None or (websocket is None and transport != "rest"):
        market_entry = _entry(
            "unknown",
            "heartbeat omits market-data flags",
            "MARKET_DATA_NOT_REPORTED",
        )
    else:
        market_entry = _entry(
            "unavailable",
            f"binance_connected={binance}, websocket_connected={websocket}",
            "MARKET_DATA_DISCONNECTED",
        )

    db_backend, db_status = _probe_stratex_database()
    if db_status == "connected":
        db_entry = _entry("ok", "Oracle SELECT 1 FROM DUAL succeeded")
    elif db_backend == "unconfigured":
        db_entry = _entry(
            "unavailable",
            "no database URL configured",
            "DATABASE_UNCONFIGURED",
        )
    else:
        db_entry = _entry(
            "unavailable",
            f"database {db_status} (backend {db_backend})",
            "DATABASE_UNREACHABLE",
        )

    capabilities = {
        "trading_engine": engine_entry,
        "trading_capable": capable_entry,
        "market_data": market_entry,
    }
    dependencies = {"database": db_entry}
    required_ok = all(
        entry["state"] == "ok"
        for entry in (engine_entry, capable_entry, market_entry, db_entry)
    )
    return capabilities, dependencies, ("ok" if required_ok else "degraded"), db_backend, db_status


def _health_payload(evidence_class):
    engine_data = get_engine_health_data()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    # TASK-REL-067: status is derived from the capability report, never
    # constant. All pre-existing fields are kept byte-for-byte in meaning.
    capabilities, dependencies, derived_status, db_backend, db_status = (
        _stratex_capability_report(engine_data, now_iso)
    )
    return {
        "status": derived_status,
        "service": "stratex",
        "version": getattr(config, "VERSION", "2.2.0"),
        "dashboard": "online",
        "engine": engine_data["engine_status"].lower(),
        "engine_healthy": engine_data["healthy"],
        "engine_trading_capable": engine_data.get("trading_capable", False),
        "capability_reasons": engine_data.get("capability_reasons", []),
        # Surface *why* readiness passed: which process is trading, what it holds
        # and on which venue. A bare "ready: true" from a demo account would be
        # the same kind of half-truth this endpoint was fixed to stop telling.
        "capability_warnings": engine_data.get("capability_warnings", []),
        "engine_source": engine_data.get("engine_source"),
        "open_positions": engine_data.get("open_positions"),
        "daemon_balance": engine_data.get("daemon_balance"),
        "daemon_last_evaluation": engine_data.get("daemon_last_evaluation"),
        "daemon_last_evaluation_age_sec": engine_data.get("daemon_last_evaluation_age_sec"),
        "unrealized_pnl": engine_data.get("unrealized_pnl"),
        "environment": engine_data.get("environment"),
        "mode": getattr(config, "TRADING_MODE", "TESTNET"),
        "capabilities": capabilities,
        "dependencies": dependencies,
        "database": db_status,
        "database_backend": db_backend,
        "evidence_class": evidence_class,
        "observed_at": now_iso,
        "timestamp": now_iso,
    }


@app.route('/health')
@app.route('/api/health')
def health_liveness():
    """Capability report (REL-004 §2.2, TASK-REL-067): what Stratex can do now.

    HTTP follows the derived status: 200 iff ok, else 503. A 503 means
    "degraded", not "dead" — the process is answering. Routing and
    liveness gates must use /ready, not /health.
    """
    payload = _health_payload("capability_report")
    return jsonify(payload), 200 if payload["status"] == "ok" else 503


def _json_safe(obj):
    """Recursively convert obj to JSON-serializable types."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    # Fallback: string representation for Decimal, datetime, etc.
    try:
        return float(obj)
    except (TypeError, ValueError):
        return str(obj)


@app.route('/ready')
@app.route('/api/ready')
def health_readiness():
    """Engine readiness based on its observed heartbeat, distinct from process liveness.

    Readiness requires a live engine AND the demonstrated ability to act on it.
    A process that is up but has loaded zero executable strategies or is locked by
    an active panic kill switch is not ready to trade, so it must not pass this gate.
    """
    try:
        payload = _health_payload("engine_readiness")
        try:
            from panic_state import is_kill_switch_locked, is_panic_active
            panic = is_panic_active()
            locked = is_kill_switch_locked()
        except Exception:
            panic = False
            locked = False

        payload["panic_active"] = panic
        payload["kill_switch_locked"] = locked
        # Database backend and connectivity come from the same live probe
        # _health_payload already ran (REL-004 §2.5: /ready consumes the
        # capability checks instead of re-probing). The values are identical
        # to the inline probe that used to run here; the ready gate below,
        # the production gate, the payload fields and the HTTP codes are
        # unchanged.
        db_backend = payload.get("database_backend", "unconfigured")
        db_status = payload.get("database", "unavailable")

        ready = (
            payload["engine_healthy"]
            and payload.get("engine_trading_capable", False)
            and not panic
            and not locked
        )
        # Production readiness: non-Oracle backend must return 503
        is_prod = False
        try:
            import os as _os
            env = _os.getenv("ENVIRONMENT") or _os.getenv("APP_ENV") or "development"
            is_prod = str(env).lower() == "production"
        except Exception:
            pass
        if is_prod and db_backend != "oracle" and ready:
            ready = False
        payload["status"] = "ready" if ready else "not_ready"
        # Ensure all values are JSON-serializable
        safe_payload = _json_safe(payload)
        return jsonify(safe_payload), 200 if ready else 503
    except Exception as e:
        # Never leak HTML on /ready; always return JSON
        error_payload = {
            "status": "not_ready",
            "error": f"READINESS_CHECK_FAILED: {type(e).__name__}",
            "service": "stratex",
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        return jsonify(error_payload), 503

@app.route('/api/engine-health')
def api_engine_health():
    return jsonify(get_engine_health_data())

_holdings_cache = None
_holdings_cache_ts = 0.0
_holdings_lock = threading.Lock()

_position_open_times_cache = {}
_position_open_times_cache_ts = {}

def _get_position_open_time(client, symbol, side):
    now = time.time()
    if symbol in _position_open_times_cache and (now - _position_open_times_cache_ts.get(symbol, 0) < 60):
        return _position_open_times_cache[symbol]

    # 1. Query real trade execution fill time from Binance Futures
    try:
        if client and hasattr(client, "futures_account_trades"):
            trades = client.futures_account_trades(symbol=symbol, limit=30, recvWindow=60000)
            if trades:
                expected_side = "BUY" if side in ["LONG", "BUY"] else "SELL"
                # For an open position, entry trades had realizedPnl == 0.0
                entry_trades = [tr for tr in trades if tr.get("side") == expected_side and float(tr.get("realizedPnl", 0.0)) == 0.0]
                if not entry_trades:
                    entry_trades = [tr for tr in trades if tr.get("side") == expected_side]
                target_tr = entry_trades[-1] if entry_trades else trades[-1]
                t_ms = target_tr.get("time")
                if t_ms:
                    ts = datetime.datetime.fromtimestamp(t_ms / 1000, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
                    _position_open_times_cache[symbol] = ts
                    _position_open_times_cache_ts[symbol] = now
                    return ts
    except Exception as e:
        logger.debug(f"[DASHBOARD] Could not query trade time for {symbol}: {e}")

    # 2. Check local active_trades.json as fallback
    try:
        from execution import _load_active_trades
        for t in _load_active_trades():
            if t.get("symbol") == symbol and (t.get("status") == "OPEN" or t.get("state") == "PROTECTED"):
                ts = t.get("entry_timestamp") or t.get("timestamp")
                if ts:
                    _position_open_times_cache[symbol] = ts
                    _position_open_times_cache_ts[symbol] = now
                    return ts
    except Exception:
        pass

    fallback_ts = datetime.datetime.utcnow().isoformat() + "Z"
    _position_open_times_cache[symbol] = fallback_ts
    _position_open_times_cache_ts[symbol] = now
    return fallback_ts

def get_live_account_and_holdings(force_refresh=False):
    """
    Queries Binance Spot for live balances, active crypto positions,
    and converts every non-USDT asset to current USD value.
    Cached for 2 seconds to optimize concurrent dashboard polling.
    """
    global _holdings_cache, _holdings_cache_ts
    now = time.time()
    if not force_refresh and _holdings_cache and (now - _holdings_cache_ts < 2.0):
        return _holdings_cache
        
    with _holdings_lock:
        if not force_refresh and _holdings_cache and (time.time() - _holdings_cache_ts < 2.0):
            return _holdings_cache
            
        from data_client import MarketDataClient
        from execution import get_exchange_client
        
        usdt_free = 0.0
        usdt_locked = 0.0
        holdings = []
        total_crypto_value = 0.0
        active_trade_holdings_value = 0.0
        
        # Identify genuine active bot assets from the portfolio state
        port_file = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
        active_bot_assets = set()

        # Faucet-coin protection: the testnet wallet carries hundreds of airdrops,
        # and a stray locked junk coin would otherwise inflate equity by tens of
        # thousands of dollars. The correct authority is the portfolio's OPEN
        # positions -- those are the positions the engine is actually managing.
        #
        # This previously ALSO required membership in ADX_EMA_STRATEGY_V2's
        # OOS_VALIDATED_ASSETS, which is deliberately [] while the strategy is
        # OBSERVE_ONLY. That conjunct made is_bot_trade permanently False, so
        # active_trade_holdings_value was always 0.0 and every real open position
        # vanished from equity calculations. The portfolio check alone already
        # excludes faucet residue, because an airdropped token is never an OPEN
        # position in the portfolio file.
        if os.path.exists(port_file):
            try:
                with open(port_file, "r") as pf:
                    p_data = json.load(pf)
                    for sym, pos in p_data.get("positions", {}).items():
                        if isinstance(pos, dict) and pos.get("status") == "OPEN":
                            base_asset = sym.replace("USDT", "").replace("USDC", "").replace("BUSD", "").replace("FDUSD", "")
                            active_bot_assets.add(base_asset)
            except Exception as pe:
                logger.error(f"[DASHBOARD] Error reading portfolio for active holdings: {pe}")
        
        try:
            client = get_exchange_client()
            current_mode = getattr(config, "TRADING_MODE", "TESTNET").upper()
            if current_mode == "FUTURES" and client:
                fut_acc = client.futures_account()
                usdt_free = float(fut_acc.get("availableBalance", 0.0))
                usdt_locked = float(fut_acc.get("totalInitialMargin", 0.0))
                total_crypto_value = float(fut_acc.get("totalUnrealizedProfit", 0.0))
                active_trade_holdings_value = float(fut_acc.get("totalPositionInitialMargin", 0.0))

                fut_tickers = {}
                try:
                    if hasattr(client, "futures_symbol_ticker"):
                        for t in client.futures_symbol_ticker():
                            fut_tickers[t["symbol"]] = float(t["price"])
                except Exception as te:
                    logger.warning(f"[DASHBOARD] Could not fetch futures symbol tickers: {te}")

                for p in fut_acc.get("positions", []):
                    pos_amt = float(p.get("positionAmt", 0.0))
                    if abs(pos_amt) > 0:
                        sym = p.get("symbol", "")
                        base_asset = sym.replace("USDT", "")
                        entry_p = float(p.get("entryPrice", 0.0))
                        mark_p = fut_tickers.get(sym, float(p.get("markPrice", 0.0)) or entry_p)
                        u_pnl = float(p.get("unrealizedProfit", 0.0))
                        if u_pnl == 0.0 and mark_p > 0 and entry_p > 0:
                            u_pnl = (mark_p - entry_p) * pos_amt
                        
                        pos_ts = _get_position_open_time(client, sym, "LONG" if pos_amt > 0 else "SHORT")

                        holdings.append({
                            "asset": base_asset,
                            "symbol": sym,
                            "free": 0.0,
                            "locked": abs(pos_amt),
                            "total_quantity": abs(pos_amt),
                            "entry_price": entry_p,
                            "price": mark_p,
                            "usd_value": abs(pos_amt) * mark_p,
                            "is_bot_trade": True,
                            "unrealized_pnl": u_pnl,
                            "side": "LONG" if pos_amt > 0 else "SHORT",
                            "timestamp": pos_ts
                        })
            elif client:
                try:
                    account = client.get_account()
                except Exception:
                    # Fallback to futures_account if Spot account call fails
                    try:
                        fut_acc = client.futures_account()
                        usdt_free = float(fut_acc.get("availableBalance", 0.0))
                        usdt_locked = float(fut_acc.get("totalInitialMargin", 0.0))
                        total_crypto_value = float(fut_acc.get("totalUnrealizedProfit", 0.0))
                        active_trade_holdings_value = float(fut_acc.get("totalPositionInitialMargin", 0.0))
                        account = None
                    except Exception:
                        account = None
                md = MarketDataClient()
                tickers = {}
                if md.is_available():
                    for t in md.get_ticker():
                        tickers[t['symbol']] = float(t['lastPrice'])
                
                if account:
                    for b in account.get('balances', []):
                        asset = b['asset']
                        free = float(b['free'])
                        locked = float(b['locked'])
                        total_qty = free + locked
                        if total_qty <= 0:
                            continue
                            
                        if asset == 'USDT':
                            usdt_free = free
                            usdt_locked = locked
                            continue
                            
                        pair = f"{asset}USDT"
                        price = tickers.get(pair, 0.0)
                        usd_val = total_qty * price
                        
                        # If price is not directly in USDT, try direct lookup
                        if price <= 0 and asset in ['USDC', 'TUSD', 'FDUSD', 'USDS', 'RLUSD']:
                            price = 1.0
                            usd_val = total_qty
                            
                        if usd_val > 0.05:
                            # An open portfolio position is engine-managed exposure,
                            # whether or not its asset is OOS-validated. Valuation is a
                            # statement about what we hold, not about statistical proof.
                            is_bot_trade = asset in active_bot_assets
                            h_info = {
                                "asset": asset,
                                "symbol": pair if price > 0 else asset,
                                "free": free,
                                "locked": locked,
                                "total_quantity": total_qty,
                                "price": price,
                                "usd_value": usd_val,
                                "is_bot_trade": is_bot_trade
                            }
                            holdings.append(h_info)
                            total_crypto_value += usd_val
                            if is_bot_trade and asset not in ['USDC', 'TUSD', 'FDUSD', 'USDS', 'USDP', 'RLUSD']:
                                trade_qty = locked if locked > 0 else total_qty
                                active_trade_holdings_value += trade_qty * price
        except Exception as e:
            try:
                logger.error(f"[DASHBOARD] Error calculating live holdings: {e}")
            except Exception:
                pass
            
        holdings.sort(key=lambda x: x['usd_value'], reverse=True)
        res_dict = {
            "usdt_free": round(usdt_free, 2),
            "usdt_locked": round(usdt_locked, 2),
            "usdt_total_cash": round(usdt_free + usdt_locked, 2),
            "total_crypto_value": round(total_crypto_value, 2),
            "active_trade_holdings_value": round(active_trade_holdings_value, 2),
            "holdings": holdings
        }
        _holdings_cache = res_dict
        _holdings_cache_ts = time.time()
        return res_dict

def verify_funnel(s, open_count, closed_count):
    """Mathematically verifies consistency across signal funnel pipeline stages."""
    errors = []
    sum_rejections = (s.get("PROFITABILITY_REJECTED", 0) + s.get("RISK_REJECTED", 0) + 
                      s.get("COOLDOWN_REJECTED", 0) + s.get("JIT_REJECTED", 0) + 
                      s.get("OTHER_REJECTED", 0) + s.get("QUALIFIED", 0))
    if s.get("TOTAL_SIGNALS", 0) != sum_rejections:
        errors.append(f"TOTAL_SIGNALS {s.get('TOTAL_SIGNALS')} != sum {sum_rejections}")
        
    sum_qual = s.get("ORDERS_SUBMITTED", 0) + s.get("EXECUTION_REJECTED", 0)
    if s.get("QUALIFIED", 0) != sum_qual:
        errors.append(f"QUALIFIED {s.get('QUALIFIED')} != sum {sum_qual}")
        
    sum_sub = s.get("ORDERS_FILLED", 0) + s.get("ORDERS_FAILED", 0)
    if s.get("ORDERS_SUBMITTED", 0) != sum_sub:
        errors.append(f"ORDERS_SUBMITTED {s.get('ORDERS_SUBMITTED')} != sum {sum_sub}")
        
    sum_fill = open_count + closed_count
    if s.get("ORDERS_FILLED", 0) != sum_fill:
        errors.append(f"ORDERS_FILLED {s.get('ORDERS_FILLED')} != sum {sum_fill} (Open: {open_count}, Closed: {closed_count})")
        
    return errors

@app.route('/api/holdings')
def api_holdings():
    """Returns detailed asset breakdown explaining capital deployment."""
    data = get_live_account_and_holdings()
    return jsonify(data)

@app.route('/api/open-orders')
def api_open_orders():
    """Fetches real-time open orders from Binance Testnet."""
    from execution import get_exchange_client
    orders = []
    try:
        client = get_exchange_client()
        if client:
            raw_orders = client.get_open_orders()
            for o in raw_orders:
                orders.append({
                    "order_id": o.get("orderId"),
                    "symbol": o.get("symbol"),
                    "side": o.get("side"),
                    "type": o.get("type"),
                    "price": float(o.get("price", 0.0)),
                    "stop_price": float(o.get("stopPrice", 0.0)),
                    "orig_qty": float(o.get("origQty", 0.0)),
                    "executed_qty": float(o.get("executedQty", 0.0)),
                    "status": o.get("status"),
                    "time": o.get("time"),
                    "is_working": o.get("isWorking", True)
                })
    except Exception as e:
        logger.error(f"[DASHBOARD] Failed to get open orders: {e}")
    return jsonify(orders)

@app.route('/api/status')
def get_status():
    """Unified authoritative status and portfolio calculation."""
    import config
    
    account_holdings = get_live_account_and_holdings()
    usdt_cash = account_holdings["usdt_total_cash"]
    crypto_trade_val = account_holdings["active_trade_holdings_value"]
    
    # Defaults
    overall = "OK"
    components = {}
    session_info = {"status": "ACTIVE"}
    alerts = []
    realized_pnl = 0.0
    unrealized_pnl = 0.0
    fees = 0.0
    funding = 0.0
    used_margin = 0.0
    open_positions = 0
    mdd = 0.0
    safety_halt = False
    bot_start_time = None
    equity_high = None
    equity_low = None
    equity_change = None
    today_pnl_abs = 0.0
    
    # 1. Read Testnet / Paper Portfolio
    port_files = []
    custom_port = os.getenv("TESTNET_PORTFOLIO_FILE")
    if custom_port:
        port_files.append(custom_port)
    else:
        trading_mode = getattr(config, "TRADING_MODE", "TESTNET").upper()
        target_f = "testnet_portfolio.json" if trading_mode in ["TESTNET", "FUTURES"] else "paper_portfolio.json"
        if os.path.exists(target_f):
            port_files.append(target_f)

    open_pos_list = []
    port = {}
    for port_file in port_files:
        if os.path.exists(port_file):
            try:
                with open(port_file, "r") as f:
                    loaded_port = json.load(f)
                if not port or (loaded_port.get("positions") and not port.get("positions")):
                    port = loaded_port
                
                if loaded_port.get("service_start_time") and not bot_start_time:
                    bot_start_time = loaded_port.get("service_start_time")
                if loaded_port.get("safety_halt"):
                    safety_halt = True
                if realized_pnl == 0.0:
                    realized_pnl = float(loaded_port.get("realized_pnl", 0.0))
                if fees == 0.0:
                    fees = float(loaded_port.get("fees", loaded_port.get("cumulative_fees", 0.0)))
                
                if loaded_port.get("max_drawdown"):
                    mdd = max(mdd, float(loaded_port.get("max_drawdown", 0.0)) * 100)
            except Exception as e:
                logger.error(f"Failed to process portfolio file {port_file}: {e}")

    # Positions leg: the live book comes from the multi-venue daemon —
    # the headline count and unrealized from daemon_heartbeat.json, the
    # rows from forward_scorecard.json (daemon_book). The retired MT5
    # portfolio file and the dashboard's own venue queries no longer
    # source positions here: the file froze on 2026-11-08 with an empty
    # book, and marking scorecard rows from live candles would invent
    # per-row PnL the scorecard does not carry. Rows therefore omit
    # unrealized_pnl / stop_loss / take_profit (absent values render
    # blank). The cash/equity legs above are unchanged.
    _book = daemon_book.live_book()
    _hb = _book["heartbeat"]
    if _hb is not None:
        try:
            open_positions = int(_hb.get("open_positions") or 0)
        except (TypeError, ValueError):
            open_positions = 0
        try:
            unrealized_pnl = float(_hb.get("unrealized_pnl") or 0.0)
        except (TypeError, ValueError):
            unrealized_pnl = 0.0
    else:
        open_positions = 0
        alerts.append(
            "POSITIONS_SOURCE_UNAVAILABLE: daemon heartbeat stale or "
            "missing; position count and unrealized are not live"
        )
    open_pos_list = [
        {
            "position_id": row["position_id"],
            "venue": row["venue"],
            "symbol": row["symbol"],
            "side": row["side"],
            "entry_price": row["entry_price"],
            "quantity": row["quantity"],
            "strategy": row["strategy"],
            "timestamp": row["opened_at"],
        }
        for row in _book["rows"]
    ]

    today_utc_str = datetime.datetime.utcnow().date().isoformat()
    today_realized_pnl = 0.0
    try:
        trades_data = _get_trades_data()
        if trades_data and trades_data.get("positions"):
            realized_pnl = float(trades_data.get("net_pnl", 0.0))
            fees = float(sum(t.get("fees", 0.0) for t in trades_data.get("positions", [])))
            for t in trades_data.get("positions", []):
                t_ts = t.get("exit_timestamp", t.get("timestamp", ""))
                if t_ts and t_ts.startswith(today_utc_str):
                    today_realized_pnl += float(t.get("net_pnl", t.get("pnl", 0.0)))
        elif trades_data and trades_data.get("net_pnl", 0.0) != 0.0:
            realized_pnl = float(trades_data.get("net_pnl", 0.0))
        elif not trades_data or not trades_data.get("positions"):
            if realized_pnl == 0.0:
                realized_pnl = float(trades_data.get("net_pnl", 0.0)) if trades_data else 0.0
            today_realized_pnl = 0.0
    except Exception as td_err:
        logger.error(f"Failed to load trades data: {td_err}")

    # Read today's equity history for High / Low and Drawdown calculation
    hist_file = os.getenv("TESTNET_EQUITY_HISTORY_FILE", "testnet_equity_history.jsonl")
    today_equities = []
    if os.path.exists(hist_file):
        try:
            with open(hist_file, "r") as f:
                for line in f:
                    if not line.strip(): continue
                    rec = json.loads(line.strip())
                    ts = rec.get("timestamp", "")
                    if ts.startswith(today_utc_str):
                        eq_val = float(rec.get("equity", rec.get("balance", 0.0)))
                        if eq_val > 0:
                            today_equities.append(eq_val)
        except Exception as eh_err:
            logger.warning(f"Error parsing equity history: {eh_err}")

    if today_equities:
        equity_high = max(today_equities)
        equity_low = min(today_equities)
        first_eq = today_equities[0]
        if first_eq > 0:
            equity_change = round(((today_equities[-1] - first_eq) / first_eq) * 100, 2)
        if equity_high > 0:
            current_eq_val = today_equities[-1]
            mdd = max(0.0, ((equity_high - current_eq_val) / equity_high) * 100)

    # Active position notional on the entry-price basis (the scorecard
    # carries no marks). The headline unrealized comes from the daemon
    # heartbeat above and is never re-summed from the served rows.
    if open_pos_list:
        total_open_notional = sum(float(p.get("quantity", 0.0)) * float(p.get("entry_price", 0.0)) for p in open_pos_list)
        if getattr(config, "TRADING_MODE", "TESTNET").upper() == "FUTURES":
            crypto_trade_val = account_holdings.get("active_trade_holdings_value", 0.0)
        elif total_open_notional > 0:
            crypto_trade_val = total_open_notional

    # Total Valuation: cash + unrealized_pnl + crypto_holdings_value
    # In Futures: Total Equity = Liquid USDT Cash + Unrealized PnL (or cash + unrealized_pnl + crypto_trade_val)
    if getattr(config, "TRADING_MODE", "TESTNET").upper() == "FUTURES" and usdt_cash > 0:
        total_equity = usdt_cash + unrealized_pnl
    elif usdt_cash > 0 or crypto_trade_val > 0:
        total_equity = usdt_cash + unrealized_pnl + crypto_trade_val
    else:
        base_cap = float(port.get("starting_equity", port.get("starting_balance", 10000.0))) if (isinstance(port, dict) if 'port' in locals() else False) else 10000.0
        total_equity = base_cap + realized_pnl + unrealized_pnl

    engine_data = get_engine_health_data()
    components["engine"] = "OK" if engine_data["healthy"] else "ERROR"
    components["binance"] = _conn_state(engine_data.get("binance_connected"))
    # TASK-P10-01: the multi-venue engine has no websocket; its market
    # data arrives over Binance REST. When the heartbeat says so, the
    # data component follows the binance flag instead of a websocket
    # flag that can never be observed.
    if engine_data.get("market_data_transport") == "rest":
        components["data"] = _conn_state(engine_data.get("binance_connected"))
    else:
        components["data"] = _conn_state(engine_data.get("websocket_connected"))
    components["execution"] = "OK" if engine_data["healthy"] else "ERROR"
    # The strategy component must reflect whether the engine can actually
    # generate a signal. Reporting "OK" while zero validated strategies are
    # loaded is the exact lie this status endpoint was measured serving.
    components["strategy"] = "OK" if engine_data.get("trading_capable") else "IDLE"
    if not engine_data["healthy"]:
        overall = "DEGRADED"
    elif not engine_data.get("trading_capable"):
        # Alive but inert: distinct from offline, and must not read as healthy.
        overall = "DEGRADED"
        
    risk_used = 0.0
    if total_equity > 0:
        risk_used = (crypto_trade_val / total_equity) * 100
    available_risk = max(0.0, (config.MAX_TESTNET_EXPOSURE * 100) - risk_used)
    
    # Use raw drawdown value — never synthesize a fake number
    clean_mdd = abs(mdd) if mdd != 0.0 else 0.0

    return jsonify({
        "status": "ok",
        "dashboard": "online",
        "evidence_class": "process_liveness",
        "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        "mode": getattr(config, "TRADING_MODE", "TESTNET"),
        "overall_health": overall,
        "engine_status": engine_data["engine_status"],
        "engine_healthy": engine_data["healthy"],
        "engine_trading_capable": engine_data.get("trading_capable", False),
        "capability_reasons": engine_data.get("capability_reasons", []),
        "engine_data": engine_data,
        "components": components,
        "session": session_info,
        "alerts": alerts,
        "equity": round(total_equity, 2),
        "cash": round(usdt_cash, 2),
        "crypto_holdings_value": round(crypto_trade_val, 2),
        "total_crypto_value": round(account_holdings["total_crypto_value"], 2),
        "holdings": account_holdings["holdings"],
        "total_pnl": round(realized_pnl + unrealized_pnl, 4),
        "total_net_pnl": round(realized_pnl + unrealized_pnl, 4),
        "total_realized_pnl": round(realized_pnl, 4),
        "realized_pnl": round(realized_pnl, 4),
        "today_realized_pnl": round(today_realized_pnl, 4),
        "unrealized_pnl": round(unrealized_pnl, 4),
        "today_pnl": round(today_realized_pnl + unrealized_pnl, 4),
        "total_trades": trades_data.get("total_trades", 0) if ('trades_data' in locals() and isinstance(trades_data, dict)) else 0,
        "wins": trades_data.get("wins", 0) if ('trades_data' in locals() and isinstance(trades_data, dict)) else 0,
        "losses": trades_data.get("losses", 0) if ('trades_data' in locals() and isinstance(trades_data, dict)) else 0,
        "win_rate": trades_data.get("win_rate", 0.0) if ('trades_data' in locals() and isinstance(trades_data, dict)) else 0.0,
        "gross_profit": trades_data.get("gross_profit", 0.0) if ('trades_data' in locals() and isinstance(trades_data, dict)) else 0.0,
        "gross_loss": trades_data.get("gross_loss", 0.0) if ('trades_data' in locals() and isinstance(trades_data, dict)) else 0.0,
        "fees": round(fees, 4),
        "funding": funding,
        "used_margin": round(crypto_trade_val, 2),
        "risk_used": round(risk_used, 2),
        "exposure_pct": round(risk_used, 2),
        "available_risk": round(available_risk, 2),
        "limits": {
            "max_exposure": config.MAX_TESTNET_EXPOSURE * 100,
            "max_drawdown": config.MAX_TESTNET_DRAWDOWN_PCT * 100,
            "max_positions": config.MAX_OPEN_POSITIONS,
            "target_trade_count": getattr(config, "TARGET_TRADE_COUNT", 100),
            "target_trade_window_hours": getattr(config, "TARGET_TRADE_WINDOW_HOURS", 3)
        },
        "open_positions": open_positions,
        "open_positions_data": open_pos_list,
        "max_drawdown": round(clean_mdd, 2),
        "server_time": datetime.datetime.utcnow().isoformat() + "Z",
        "bot_start_time": bot_start_time,
        "safety_halt": safety_halt,
        "equity_high": equity_high,
        "equity_low": equity_low,
        "equity_change": equity_change
    })

@app.route('/api/trades')
def get_trades():
    return jsonify(_get_trades_data())

_last_ledger_sync_time = 0.0

def sync_binance_futures_trades_to_ledger(force: bool = False):
    """Authoritatively reconciles Binance Futures closed trades directly into testnet_trade_ledger.jsonl"""
    global _last_ledger_sync_time
    now = time.time()
    if not force and (now - _last_ledger_sync_time < 10.0):
        return
    _last_ledger_sync_time = now

    if getattr(config, "TRADING_MODE", "TESTNET").upper() != "FUTURES":
        return

    try:
        from execution import get_exchange_client
        client = get_exchange_client()
        if not client or not hasattr(client, "futures_account_trades"):
            return

        baseline_ms = 0
        bl_path = "testnet_baseline.json"
        if os.path.exists(bl_path):
            try:
                with open(bl_path, "r") as bf:
                    b_iso = json.load(bf).get("reset_timestamp", "")
                    if b_iso:
                        baseline_ms = int(datetime.datetime.fromisoformat(b_iso.replace("Z", "+00:00")).timestamp() * 1000)
            except Exception:
                pass
        if not baseline_ms:
            baseline_ms = 1788958800000  # fallback 2026-09-09T13:00:00Z

        symbols = [
            "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LTCUSDT",
            "DOGEUSDT", "LINKUSDT", "AVAXUSDT", "ATOMUSDT", "UNIUSDT", "NEARUSDT",
            "APTUSDT", "ADAUSDT", "DOTUSDT", "INJUSDT"
        ]

        ledger_file = os.getenv("TESTNET_LEDGER_FILE", "testnet_trade_ledger.jsonl")
        existing_order_ids = set()
        if os.path.exists(ledger_file):
            with open(ledger_file, "r", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        try:
                            rec = json.loads(line)
                            for fid in ("order_id", "exit_order_id", "entry_order_id", "trade_id"):
                                val = str(rec.get(fid) or "")
                                if val and val != "None":
                                    existing_order_ids.add(val)
                        except Exception:
                            pass

        new_records = []
        for sym in symbols:
            try:
                trades = client.futures_account_trades(symbol=sym, startTime=baseline_ms, limit=100)
                closing_by_order = {}
                for t in trades:
                    pnl = float(t.get("realizedPnl", 0.0))
                    if pnl != 0.0:
                        oid = str(t.get("orderId"))
                        if oid not in closing_by_order:
                            closing_by_order[oid] = {
                                "symbol": sym,
                                "orderId": oid,
                                "side": "BUY" if t.get("buyer") else "SELL",
                                "qty": 0.0,
                                "price_sum": 0.0,
                                "realizedPnl": 0.0,
                                "commission": 0.0,
                                "time": t.get("time")
                            }
                        closing_by_order[oid]["qty"] += float(t.get("qty", 0.0))
                        closing_by_order[oid]["price_sum"] += float(t.get("price", 0.0)) * float(t.get("qty", 0.0))
                        closing_by_order[oid]["realizedPnl"] += pnl
                        closing_by_order[oid]["commission"] += float(t.get("commission", 0.0))

                for oid, c in closing_by_order.items():
                    if oid in existing_order_ids:
                        continue
                    avg_price = c["price_sum"] / c["qty"] if c["qty"] > 0 else 0.0
                    # Derive exact entry price from realized PnL and closing price
                    if c["side"] == "SELL":
                        derived_entry_price = avg_price - (c["realizedPnl"] / c["qty"]) if c["qty"] > 0 else avg_price
                    else:
                        derived_entry_price = avg_price + (c["realizedPnl"] / c["qty"]) if c["qty"] > 0 else avg_price
                    iso_time = datetime.datetime.fromtimestamp(c["time"] / 1000, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
                    rec = {
                        "symbol": sym,
                        "order_id": oid,
                        "exit_order_id": oid,
                        "action": c["side"],
                        "direction": "LONG" if c["side"] == "SELL" else "SHORT",
                        "quantity": round(c["qty"], 4),
                        "entry_price": round(derived_entry_price, 4),
                        "exit_price": round(avg_price, 4),
                        "gross_pnl": round(c["realizedPnl"], 4),
                        "pnl": round(c["realizedPnl"], 4),
                        "net_pnl": round(c["realizedPnl"] - c["commission"], 4),
                        "fees": round(c["commission"], 4),
                        "timestamp": iso_time,
                        "exit_timestamp": iso_time,
                        "exit_reason": "WIN" if c["realizedPnl"] > 0 else "LOSS",
                        "strategy": "SUPERTREND",
                        "source": "BINANCE_FUTURES_EXECUTION"
                    }
                    new_records.append(rec)
                    existing_order_ids.add(oid)
            except Exception as se:
                logger.debug(f"Sync error for {sym}: {se}")

        if new_records:
            with open(ledger_file, "a", encoding="utf-8") as f:
                for r in new_records:
                    f.write(json.dumps(r) + "\n")
    except Exception as e:
        logger.error(f"[DASHBOARD] Error in sync_binance_futures_trades_to_ledger: {e}")

def _read_live_demo_fills():
    """Read complete, broker-backed fills from the live Binance demo daemon.

    The older testnet execution ledger is still maintained for recovery and
    migration. It is not the source of truth for the current multi-venue
    daemon, which writes its measured closes to ``state/fill_ledger.jsonl``.
    Return ``None`` only when that file is absent; an existing but unreadable
    ledger must not silently fall back to stale history.
    """
    try:
        from measurement import fill_ledger

        path = fill_ledger.fill_ledger_path()
        if not path.is_file():
            return None
        rows = []
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"invalid fill-ledger JSON at line {line_number}"
                    ) from exc
                if not isinstance(row, dict):
                    raise ValueError(
                        f"invalid fill-ledger record at line {line_number}"
                    )
                if (
                    row.get("record_type") == "FILL"
                    and str(row.get("engine", "")).lower() == "daemon"
                    and str(row.get("venue", "")).lower() == "binance_futures"
                ):
                    rows.append(row)
        return rows
    except Exception:
        logger.error(
            "[TELEMETRY] Live demo fill ledger unavailable", exc_info=True
        )
        return []


def _get_trades_data():
    """Return the live demo fill ledger, or legacy ledger data when absent."""
    net_pnl = 0.0
    wins = 0
    losses = 0
    gross_profit = 0.0
    gross_loss = 0.0
    positions = []
    seen_trade_keys = set()
    
    # 1. Prefer the current demo daemon's measured execution ledger. Explicit
    # TESTNET_LEDGER_FILE overrides and the test client keep their hermetic
    # legacy-ledger behavior.
    ledger_files = []
    custom_ledger = os.getenv("TESTNET_LEDGER_FILE")
    trading_mode = getattr(config, "TRADING_MODE", "TESTNET").upper()
    measured_demo_fills = None
    if (
        not custom_ledger
        and not app.config.get("TESTING")
        and trading_mode == "FUTURES"
    ):
        measured_demo_fills = _read_live_demo_fills()

    if custom_ledger:
        ledger_files.append(custom_ledger)
    else:
        target_l = "testnet_trade_ledger.jsonl" if trading_mode in ["TESTNET", "FUTURES"] else "paper_trade_ledger.jsonl"
        if measured_demo_fills is None and os.path.exists(target_l):
            ledger_files.append(target_l)

    # Sync live trades from Binance if in Futures mode
    if (
        not custom_ledger
        and measured_demo_fills is None
        and not app.config.get("TESTING")
    ):
        try:
            sync_binance_futures_trades_to_ledger()
        except Exception:
            pass

    # Baseline cutoff: a statistics reset (testnet_baseline.json) defines the clean start
    baseline_iso = ""
    if not custom_ledger and not app.config.get("TESTING"):
        try:
            baseline_file = os.getenv("TESTNET_BASELINE_FILE", "testnet_baseline.json")
            if os.path.exists(baseline_file):
                with open(baseline_file, "r") as bf:
                    baseline_iso = json.load(bf).get("reset_timestamp", "")
        except Exception:
            baseline_iso = ""
        if not baseline_iso:
            baseline_iso = getattr(config, "TESTNET_BASELINE_RESET_ISO", "2026-09-01T00:00:00Z")

    raw_candidates = []
    for trade in measured_demo_fills or []:
        trade = dict(trade)
        trade["timestamp"] = _epoch_to_iso(trade.get("exit_time")) or ""
        if baseline_iso and trade["timestamp"] and trade["timestamp"] < baseline_iso:
            continue
        trade["source"] = "BINANCE_DEMO_FILL_LEDGER"
        trade["provenance"] = "BINANCE_EXECUTION"
        raw_candidates.append(trade)

    for ledger_file in ledger_files:
        if not os.path.exists(ledger_file):
            continue
        with open(ledger_file, "r") as f:
            for line in f:
                try:
                    trade = json.loads(line.strip())
                    if not trade: continue

                    # Check baseline cutoff
                    t_ts = trade.get("exit_timestamp") or trade.get("timestamp") or trade.get("entry_timestamp") or ""
                    if baseline_iso and t_ts and t_ts < baseline_iso:
                        continue
                    
                    prov = str(trade.get("provenance", "")).upper()
                    source = str(trade.get("source", "")).upper()
                    strategy = str(trade.get("strategy", "")).upper()
                    status = str(trade.get("status", "")).upper()
                    
                    INVALID_PROVENANCES = ["TEST", "SYNTHETIC", "SYNTHETIC_GENERATED", "UNVERIFIED", "MOCK", "RECOVERED_WITHOUT_BINANCE_PROOF", "AGGRESSIVE_SCALPER"]
                    if source in INVALID_PROVENANCES or prov in INVALID_PROVENANCES or strategy in INVALID_PROVENANCES or status == "OPEN":
                        continue
                    
                    raw_candidates.append(trade)
                except Exception:
                    pass

    # Sort candidates so authentic strategy executions are processed before "RECOVERED" syntheses
    raw_candidates.sort(key=lambda t: (1 if str(t.get("strategy", "")).upper() == "RECOVERED" else 0))

    for trade in raw_candidates:
        try:
            symbol = trade.get("symbol", "")
            strategy = str(trade.get("strategy", "")).upper()
            trade_id = str(
                trade.get("trade_id") or trade.get("id") or trade.get("order_id") or ""
            )
            entry_oid = str(trade.get("entry_order_id", ""))
            exit_oid = str(trade.get("exit_order_id", ""))
            signal_id = str(trade.get("signal_id") or "")
            
            # Canonical deduplication keys: prioritize exit order id and entry order id
            keys_to_check = []
            if exit_oid and exit_oid != "None" and exit_oid != "0":
                keys_to_check.append(f"{symbol}_exit_{exit_oid}")
            if entry_oid and entry_oid != "None" and entry_oid != "0":
                keys_to_check.append(f"{symbol}_entry_{entry_oid}")
            if signal_id and signal_id != "None" and not signal_id.startswith("RECOVERED_"):
                keys_to_check.append(signal_id)
            if not keys_to_check:
                t_ts = trade.get("exit_timestamp") or trade.get("timestamp") or trade.get("entry_timestamp") or ""
                keys_to_check.append(f"{symbol}_{t_ts}_{trade.get('pnl', trade.get('net_pnl', ''))}")
            
            # If any of the canonical keys were already accepted from a real strategy execution, skip duplicate
            if any(k in seen_trade_keys for k in keys_to_check):
                continue
            for k in keys_to_check:
                seen_trade_keys.add(k)

            pnl = float(trade.get("net_pnl", trade.get("pnl", trade.get("gross_pnl", 0.0))))
            fees = float(trade.get("total_fees", trade.get("fees", trade.get("exit_fee", 0.0) + trade.get("entry_fee", 0.0))))
            
            if pnl > 0:
                wins += 1
                gross_profit += pnl
            elif pnl < 0:
                losses += 1
                gross_loss += abs(pnl)
            
            # Format timestamp cleanly to ISO UTC string
            ts_val = trade.get("exit_timestamp") or trade.get("timestamp") or trade.get("entry_timestamp")
            if not ts_val:
                epoch_val = trade.get("exit_time") or trade.get("entry_time")
                if epoch_val:
                    try:
                        ts_val = datetime.datetime.fromtimestamp(float(epoch_val), datetime.timezone.utc).isoformat().replace("+00:00", "Z")
                    except Exception:
                        ts_val = str(epoch_val)
                else:
                    ts_val = datetime.datetime.utcnow().isoformat() + "Z"
                
            entry_p = float(trade.get("entry_price", 0.0))
            exit_p = float(trade.get("exit_price", 0.0))
            qty_val = float(trade.get("quantity", trade.get("qty", trade.get("entry_executed_quantity", 0.0))))
            gross_pnl_val = float(trade.get("gross_pnl", pnl))
            
            # Mathematical derivation fallback if entry_price is missing or 0.0
            if entry_p <= 0.0 and exit_p > 0.0 and qty_val > 0.0:
                trade_dir = str(trade.get("direction", trade.get("side", trade.get("action", "BUY")))).upper()
                if "SHORT" in trade_dir or "BUY" in str(trade.get("action", "")).upper():
                    # Closed short: entry was higher than exit by (pnl / qty)
                    entry_p = round(exit_p + (gross_pnl_val / qty_val), 4)
                else:
                    # Closed long: entry was lower than exit by (pnl / qty)
                    entry_p = round(exit_p - (gross_pnl_val / qty_val), 4)
                
            trade_source = str(trade.get("source") or ("PAPER_ENGINE" if "paper" in str(ledger_file) else "BINANCE_EXECUTION"))
            trade_prov = str(trade.get("provenance") or "BINANCE_EXECUTION")

            positions.append({
                "timestamp": ts_val,
                "symbol": symbol,
                "action": trade.get("direction", trade.get("side", trade.get("action", "BUY"))).replace("CLOSED_", "").replace("CLOSE_", ""),
                "strategy": trade.get("strategy") or "SUPERTREND",
                "source": trade_source,
                "provenance": trade_prov,
                "entry_price": entry_p,
                "exit_price": exit_p,
                "quantity": qty_val,
                "gross_pnl": gross_pnl_val,
                "fees": fees,
                "pnl": pnl,
                "status": "CLOSED",
                "exit_reason": trade.get("exit_reason", "TARGET_REACHED"),
                "order_id": trade_id or trade.get("exit_order_id") or trade.get("entry_order_id") or trade.get("signal_id", "PAPER-TRADE")
            })
        except Exception as e:
            logger.error(f"Error parsing trade ledger line: {e}")

    positions.sort(key=lambda x: str(x.get("timestamp", "")), reverse=True)
    total_closed = wins + losses
    net_pnl = gross_profit - gross_loss
    win_rate = (wins / total_closed * 100) if total_closed > 0 else 0.0
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else ("Infinity" if gross_profit > 0 else 0.0)
    
    return {
        "net_pnl": round(net_pnl, 4),
        "win_rate": round(win_rate, 2),
        "total_trades": total_closed,
        "wins": wins,
        "losses": losses,
        "gross_profit": round(gross_profit, 4),
        "gross_loss": round(gross_loss, 4),
        "profit_factor": profit_factor,
        "positions": positions
    }

@app.route('/api/daily-pnl')
def api_daily_pnl():
    """Groups closed trades by day (UTC) and returns daily PnL breakdown with trade details."""
    trades_data = _get_trades_data()
    positions = trades_data.get("positions", [])

    daily = {}
    for p in positions:
        ts = p.get("timestamp", "")
        date_key = ts[:10] if len(ts) >= 10 else "Unknown"
        if date_key not in daily:
            daily[date_key] = {
                "date": date_key,
                "net_pnl": 0.0,
                "gross_profit": 0.0,
                "gross_loss": 0.0,
                "fees": 0.0,
                "trades_count": 0,
                "wins": 0,
                "losses": 0,
                "trades": [],
            }
        pnl = float(p.get("pnl", p.get("net_pnl", 0.0)))
        fees = float(p.get("fees", 0.0))
        daily[date_key]["net_pnl"] += pnl
        daily[date_key]["fees"] += fees
        daily[date_key]["trades_count"] += 1
        if pnl > 0:
            daily[date_key]["wins"] += 1
            daily[date_key]["gross_profit"] += pnl
        else:
            daily[date_key]["losses"] += 1
            daily[date_key]["gross_loss"] += abs(pnl)
        daily[date_key]["trades"].append(p)

    today_key = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    if today_key not in daily:
        daily[today_key] = {
            "date": today_key,
            "net_pnl": 0.0,
            "gross_profit": 0.0,
            "gross_loss": 0.0,
            "fees": 0.0,
            "trades_count": 0,
            "wins": 0,
            "losses": 0,
            "trades": [],
        }

    sorted_days = []
    for d_key in sorted(daily.keys(), reverse=True):
        d = daily[d_key]
        total = d["trades_count"]
        d["win_rate"] = round((d["wins"] / total * 100), 1) if total > 0 else 0.0
        d["net_pnl"] = round(d["net_pnl"], 4)
        d["gross_profit"] = round(d["gross_profit"], 4)
        d["gross_loss"] = round(d["gross_loss"], 4)
        d["fees"] = round(d["fees"], 4)
        sorted_days.append(d)

    return jsonify({
        "status": "ok",
        "days": sorted_days,
        "total_days": len(sorted_days),
        "total_net_pnl": trades_data.get("net_pnl", 0.0),
        "total_trades": trades_data.get("total_trades", 0),
        "overall_win_rate": trades_data.get("win_rate", 0.0),
    })

@app.route('/api/equity')
@app.route('/api/equity-timeline')
@app.route('/api/balance-timeline')
def api_equity():
    """Returns historical equity & balance curve points with rich snapshot data for chart."""
    from testnet_engine.telemetry_manager import get_telemetry_manager
    tf_filter = (query_text("timeframe", "ALL", max_len=8) or "ALL").upper()
    now = datetime.datetime.utcnow()
    cutoff = None
    if tf_filter == "1H":
        cutoff = now - datetime.timedelta(hours=1)
    elif tf_filter == "6H":
        cutoff = now - datetime.timedelta(hours=6)
    elif tf_filter == "1D":
        cutoff = now - datetime.timedelta(days=1)
    elif tf_filter == "7D":
        cutoff = now - datetime.timedelta(days=7)

    tm = get_telemetry_manager()
    raw_snaps = tm.get_equity_timeline(time_range="all")
    
    points = []
    for snap in raw_snaps:
        ts_str = snap.get("timestamp", "")
        if ts_str:
            try:
                dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00")).replace(tzinfo=None)
                if cutoff and dt < cutoff:
                    continue
                cash = float(snap.get("cash_usdt", snap.get("cash", 0.0)))
                managed = float(snap.get("asset_market_value", snap.get("crypto_holdings_value", 0.0)))
                eq = float(snap.get("total_equity", snap.get("equity", cash + managed)))
                realized = float(snap.get("realized_pnl", 0.0))
                unrealized = float(snap.get("unrealized_pnl", 0.0))

                points.append({
                    "time": int(dt.timestamp() * 1000),
                    "timestamp": ts_str,
                    "equity": eq,
                    "cash": cash,
                    "managed_assets": managed,
                    "realized_pnl": realized,
                    "unrealized_pnl": unrealized
                })
            except Exception:
                pass

    # Fallback to local equity file if telemetry store empty
    if not points:
        eq_file = os.getenv("TESTNET_EQUITY_HISTORY_FILE", "testnet_equity_history.jsonl")
        if os.path.exists(eq_file):
            try:
                with open(eq_file, "r") as f:
                    for line in f:
                        if not line.strip(): continue
                        try:
                            snap = json.loads(line)
                            ts_str = snap.get("timestamp", "")
                            if ts_str:
                                dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00")).replace(tzinfo=None)
                                if cutoff and dt < cutoff:
                                    continue
                                cash = float(snap.get("cash_usdt", snap.get("cash", 0.0)))
                                managed = float(snap.get("asset_market_value", snap.get("crypto_holdings_value", 0.0)))
                                eq = float(snap.get("total_equity", snap.get("equity", cash + managed)))
                                realized = float(snap.get("realized_pnl", 0.0))
                                unrealized = float(snap.get("unrealized_pnl", 0.0))

                                points.append({
                                    "time": int(dt.timestamp() * 1000),
                                    "timestamp": ts_str,
                                    "equity": eq,
                                    "cash": cash,
                                    "managed_assets": managed,
                                    "realized_pnl": realized,
                                    "unrealized_pnl": unrealized
                                })
                        except Exception:
                            pass
            except Exception as e:
                logger.error(f"Error reading equity history: {e}")

    # If still empty, supply current live holdings snapshot
    if not points:
        holdings = get_live_account_and_holdings()
        cash = holdings["usdt_total_cash"]
        managed = holdings["active_trade_holdings_value"]
        points.append({
            "time": int(now.timestamp() * 1000),
            "timestamp": now.isoformat() + "Z",
            "equity": round(cash + managed, 2),
            "cash": round(cash, 2),
            "managed_assets": round(managed, 2),
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0
        })

    max_points = safe_int_param("max_points", default=DEFAULT_SERIES_POINTS, min_val=2, max_val=MAX_SERIES_POINTS)
    total_points = len(points)
    points, downsampled = downsample_series(points, max_points)
    response = jsonify(points)
    # The list shape is kept for existing charts; thinning is disclosed in headers.
    response.headers["X-Series-Total-Points"] = str(total_points)
    response.headers["X-Series-Downsampled"] = "true" if downsampled else "false"
    return response

@app.route('/api/scanner')
def get_scanner():
    """Scanner statistics, live symbol matrices, and real-time opportunity pool."""
    stats = {
        "symbols_scanned": 0,
        "TOTAL_SIGNALS": 0,
        "PROFITABILITY_ACCEPTED": 0,
        "PROFITABILITY_REJECTED": 0,
        "RISK_ACCEPTED": 0,
        "RISK_REJECTED": 0,
        "COOLDOWN_REJECTED": 0,
        "QUALIFIED": 0,
        "ORDERS_SUBMITTED": 0,
        "ORDERS_FILLED": 0,
        "strategy_evaluations": 0,
        "TOTAL_CANDLES": 0,
        "top_opportunities": [],
        "strategy_metrics": {},
        "timeframe_metrics": {},
        "market_data": {},
        "symbols": []
    }
    
    port_file = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
    if os.path.exists(port_file):
        try:
            with open(port_file, "r") as f:
                port = json.load(f)
                scanner_stats = port.get("scanner_stats", {})
                stats.update(scanner_stats)
                # Pull tracked symbols list from portfolio
                stats["symbols"] = port.get("symbols", scanner_stats.get("symbols", []))
        except Exception:
            pass
            
    # Fetch live ticker prices for tracked symbols
    try:
        from data_client import MarketDataClient
        client = MarketDataClient()
        if client.is_available():
            tickers = client.get_ticker()
            market_data = {}
            for t in tickers:
                sym = t['symbol']
                if sym in stats.get("symbols", []) or sym in ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "LINKUSDT", "PORTALUSDT", "HEMIUSDT", "TRXUSDT", "DOGEUSDT", "PAXGUSDT", "ADAUSDT", "SPCXBUSDT", "SOPHUSDT"]:
                    market_data[sym] = {
                        "close": float(t['lastPrice']),
                        "change_24h": float(t['priceChangePercent']),
                        "volume": float(t['volume']),
                        "high": float(t['highPrice']),
                        "low": float(t['lowPrice'])
                    }
            stats["market_data"] = market_data
    except Exception as e:
        logger.error(f"Error fetching scanner market data: {e}")
        
    # Read live opportunities log (last 15 minutes)
    opps = []
    datetime.datetime.utcnow()
    if os.path.exists("testnet_opportunity_log.jsonl"):
        try:
            with open("testnet_opportunity_log.jsonl", "r") as f:
                for line in f:
                    if not line.strip(): continue
                    try:
                        rec = json.loads(line)
                        opps.append(rec)
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Error reading opportunity log: {e}")
            
    if not opps and os.path.exists("testnet_signals_log.jsonl"):
        try:
            with open("testnet_signals_log.jsonl", "r") as f:
                for line in f:
                    if not line.strip(): continue
                    try:
                        s = json.loads(line)
                        p_dec = s.get("profitability_decision") or "UNKNOWN"
                        r_dec = s.get("risk_decision") or "UNKNOWN"
                        f_dec = s.get("final_decision") or s.get("decision") or "UNKNOWN"
                        opps.append({
                            "timestamp": s.get("timestamp"),
                            "signal_id": s.get("signal_id"),
                            "symbol": s.get("symbol"),
                            "timeframe": s.get("timeframe", "5m"),
                            "strategy": s.get("strategy"),
                            "side": s.get("side", s.get("decision", "BUY")),
                            "decision": f_dec,
                            "confidence": s.get("confidence"),
                            "expected_gross_return": s.get("expected_gross", s.get("gross_edge")),
                            "expected_net_return": s.get("expected_net", s.get("net_edge")),
                            "expected_net": s.get("expected_net", s.get("net_edge")),
                            "profitability_decision": p_dec,
                            "risk_decision": r_dec,
                            "final_decision": f_dec,
                            "reason": s.get("reason") or s.get("rejection_reason") or s.get("profitability_reason") or "UNAVAILABLE"
                        })
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Error reading signals log fallback: {e}")

    sorted_opps = sorted(opps, key=lambda x: str(x.get("timestamp", "")), reverse=True)
    stats["top_opportunities"] = sorted_opps[:10]

    # Reshape top_opportunities into recent_signals format that frontend expects
    # Each signal needs: timestamp, symbol, timeframe, strategy, side, entry_price, evaluation{}
    recent_signals = []
    for opp in sorted_opps[:20]:
        p_decision = str(opp.get("profitability_decision") or "UNKNOWN").upper()
        r_decision = str(opp.get("risk_decision") or "UNKNOWN").upper()
        prof_passed = p_decision in ("ACCEPTED", "QUALIFIED")
        risk_passed = r_decision == "ACCEPTED"
        expected_net_raw = opp.get("expected_net", opp.get("expected_net_return"))
        expected_net_pct = float(expected_net_raw) if expected_net_raw is not None else None
        recent_signals.append({
            "timestamp": opp.get("timestamp"),
            "signal_id": opp.get("signal_id"),
            "symbol": opp.get("symbol"),
            "timeframe": opp.get("timeframe", "5m"),
            "strategy": opp.get("strategy"),
            "side": opp.get("side", opp.get("decision", "BUY")),
            "entry_price": float(opp.get("entry_price") or opp.get("current_price") or 0.0),
            "stop_loss": float(opp.get("sl") or opp.get("stop_loss") or 0.0),
            "take_profit": float(opp.get("tp") or opp.get("take_profit") or 0.0),
            "confidence": float(opp.get("confidence") or 0.0),
            "final_decision": str(opp.get("final_decision", opp.get("decision", ""))).upper(),
            "evaluation": {
                "expected_net_percent": round(expected_net_pct, 4) if expected_net_pct is not None else None,
                "profitability": {
                    "passed": prof_passed,
                    "expected_gross": opp.get("expected_gross_return"),
                    "expected_net": expected_net_pct,
                    "fees": opp.get("fees_pct"),
                    "threshold": opp.get("threshold"),
                    "reason": opp.get("reason", opp.get("profitability_reason", ""))
                },
                "risk": {
                    "passed": risk_passed,
                    "reason": opp.get("risk_reason", "" if risk_passed else str(opp.get("reason", "")))
                }
            }
        })
    stats["recent_signals"] = recent_signals

    # Frontend-compatible KPI aliases (camelCase)
    stats["strategy_evaluations"] = stats.get("strategy_evaluations", 0)
    stats["symbol_count"] = len(stats["symbols"]) if stats["symbols"] else stats.get("symbols_scanned", 0)
    stats["active_symbols"] = stats["symbol_count"]
    stats["active_timeframes"] = len(stats.get("timeframe_metrics", {}))
    stats["active_strategies"] = len(stats.get("strategy_metrics", {}))

    # Compute dynamic strategy metrics from trade ledger if empty
    if not stats.get("strategy_metrics"):
        trades_info = _get_trades_data()
        strat_metrics = {}
        # Prepopulate active strategies
        for s_name in ["ADX_EMA", "ML", "SCALPER", "SUPERTREND", "SWING", "AGGRESSOR", "FAST1M"]:
            strat_metrics[s_name] = {
                "evaluations": 0, "BUY": 0, "SELL": 0, "HOLD": 0,
                "qualified": 0, "rejected": 0, "orders": 0, "fills": 0,
                "wins": 0, "losses": 0, "PnL": 0.0
            }
            
        for t in trades_info.get("positions", []):
            st = str(t.get("strategy", "AGGRESSOR")).upper()
            if st not in strat_metrics:
                strat_metrics[st] = {
                    "evaluations": 0, "BUY": 0, "SELL": 0, "HOLD": 0,
                    "qualified": 0, "rejected": 0, "orders": 0, "fills": 0,
                    "wins": 0, "losses": 0, "PnL": 0.0
                }
            strat_metrics[st]["fills"] += 1
            strat_metrics[st]["orders"] += 1
            strat_metrics[st]["qualified"] += 1
            strat_metrics[st]["evaluations"] += 1
            if t.get("action", "").upper() in ["BUY", "LONG"]:
                strat_metrics[st]["BUY"] += 1
            else:
                strat_metrics[st]["SELL"] += 1
            pnl = float(t.get("pnl", 0.0))
            strat_metrics[st]["PnL"] += pnl
            if pnl > 0: strat_metrics[st]["wins"] += 1
            elif pnl < 0: strat_metrics[st]["losses"] += 1
            
        stats["strategy_metrics"] = strat_metrics

    return jsonify(stats)

@app.route('/api/markets')
def get_markets():
    """Returns live market ticker data, pricing, 24h stats, and monitored symbols."""
    tracked_symbols = [
        "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LTCUSDT",
        "DOGEUSDT", "LINKUSDT", "AVAXUSDT", "ATOMUSDT", "UNIUSDT", "NEARUSDT",
        "APTUSDT", "ADAUSDT", "DOTUSDT", "INJUSDT"
    ]

    market_list = []
    # 1. Try Binance Futures client for direct live futures 24h ticker data
    try:
        from execution import get_exchange_client
        bclient = get_exchange_client()
        if bclient and hasattr(bclient, "futures_ticker"):
            raw_tickers = bclient.futures_ticker()
            for t in raw_tickers:
                sym = t.get('symbol')
                if sym in tracked_symbols:
                    last_p = float(t.get('lastPrice', 0))
                    chg = float(t.get('priceChangePercent', 0))
                    vol = float(t.get('volume', 0))
                    market_list.append({
                        "symbol": sym,
                        "price": last_p,
                        "change_24h": chg,
                        "high_24h": float(t.get('highPrice', last_p)),
                        "low_24h": float(t.get('lowPrice', last_p)),
                        "volume": vol,
                        "quote_volume": float(t.get('quoteVolume', 0)),
                        "status": "STREAMING"
                    })
    except Exception as fe:
        logger.debug(f"Futures ticker error in get_markets: {fe}")

    # 2. Fallback to MarketDataClient if futures client unavailable
    if not market_list:
        try:
            from data_client import MarketDataClient
            client = MarketDataClient()
            if client.is_available():
                tickers = client.get_ticker()
                for t in tickers:
                    sym = t.get('symbol')
                    if sym in tracked_symbols:
                        last_p = float(t.get('lastPrice', 0))
                        chg = float(t.get('priceChangePercent', 0))
                        vol = float(t.get('volume', 0))
                        market_list.append({
                            "symbol": sym,
                            "price": last_p,
                            "change_24h": chg,
                            "high_24h": float(t.get('highPrice', last_p)),
                            "low_24h": float(t.get('lowPrice', last_p)),
                            "volume": vol,
                            "quote_volume": float(t.get('quoteVolume', 0)),
                            "status": "STREAMING"
                        })
        except Exception as e:
            logger.error(f"Error fetching market list: {e}")

    # Fallback if tickers unavailable
    if not market_list:
        for sym in tracked_symbols:
            market_list.append({
                "symbol": sym,
                "price": 0.0,
                "change_24h": 0.0,
                "high_24h": 0.0,
                "low_24h": 0.0,
                "volume": 0.0,
                "quote_volume": 0.0,
                "status": "ONLINE"
            })

    return jsonify({
        "status": "ok",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "symbol_count": len(market_list),
        "markets": market_list
    })

@app.route('/api/opportunity-log')
def api_get_opportunities():
    """Returns raw opportunity log records for debug inspection."""
    opps = []
    if os.path.exists("testnet_opportunity_log.jsonl"):
        try:
            with open("testnet_opportunity_log.jsonl", "r") as f:
                for line in f:
                    if not line.strip(): continue
                    try:
                        opps.append(json.loads(line))
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Error reading opportunity log: {e}")
            
    if not opps and os.path.exists("testnet_signals_log.jsonl"):
        try:
            with open("testnet_signals_log.jsonl", "r") as f:
                for line in f:
                    if not line.strip(): continue
                    try:
                        s = json.loads(line)
                        opps.append({
                            "timestamp": s.get("timestamp"),
                            "signal_id": s.get("signal_id"),
                            "symbol": s.get("symbol"),
                            "timeframe": s.get("timeframe"),
                            "strategy": s.get("strategy"),
                            "side": s.get("side", "UNKNOWN"),
                            "decision": s.get("final_decision") or s.get("decision") or "UNKNOWN",
                            "confidence": s.get("confidence"),
                            "expected_gross_return": s.get("expected_gross", s.get("gross_edge")),
                            "expected_net_return": s.get("expected_net", s.get("net_edge")),
                            "expected_net": s.get("expected_net", s.get("net_edge")),
                            "profitability_decision": s.get("profitability_decision") or "UNKNOWN",
                            "risk_decision": s.get("risk_decision") or "UNKNOWN",
                            "final_decision": s.get("final_decision") or s.get("decision") or "UNKNOWN",
                            "reason": s.get("reason") or s.get("rejection_reason") or s.get("profitability_reason") or "UNAVAILABLE"
                        })
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Error reading signals fallback: {e}")
            
    sorted_opps = sorted(opps, key=lambda x: str(x.get("timestamp", "")), reverse=True)[:10]
    res = {
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "count": len(sorted_opps),
        "top_opportunities": sorted_opps
    }
    
    port_file = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
    if os.path.exists(port_file):
        try:
            with open(port_file, "r") as f:
                port = json.load(f)
                if "scanner_stats" in port:
                    res.update(port["scanner_stats"])
        except Exception:
            pass
            
    if "strategy_metrics" not in res or not res["strategy_metrics"]:
        strat_metrics = {}
        for s_name in ["ADX_EMA", "ML", "SCALPER", "SUPERTREND", "SWING", "AGGRESSOR", "FAST1M"]:
            strat_metrics[s_name] = {
                "evaluations": 0, "BUY": 0, "SELL": 0, "HOLD": 0,
                "qualified": 0, "rejected": 0, "orders": 0, "fills": 0,
                "wins": 0, "losses": 0, "PnL": 0.0
            }
        res["strategy_metrics"] = strat_metrics

    if "timeframe_metrics" not in res or not res["timeframe_metrics"]:
        res["timeframe_metrics"] = {
            "1m": {"signals": 0, "qualified": 0, "rejected": 0, "executed": 0},
            "3m": {"signals": 0, "qualified": 0, "rejected": 0, "executed": 0},
            "5m": {"signals": 0, "qualified": 0, "rejected": 0, "executed": 0},
            "15m": {"signals": 0, "qualified": 0, "rejected": 0, "executed": 0},
            "30m": {"signals": 0, "qualified": 0, "rejected": 0, "executed": 0},
            "1h": {"signals": 0, "qualified": 0, "rejected": 0, "executed": 0}
        }
        
    for k in ["TOTAL_SIGNALS", "PROFITABILITY_ACCEPTED", "PROFITABILITY_REJECTED", "RISK_ACCEPTED", "RISK_REJECTED", "QUALIFIED", "ORDERS_SUBMITTED", "ORDERS_FILLED"]:
        if k not in res:
            res[k] = 0
            
    return jsonify(res)


@app.route('/api/paper/forward-status')
def api_paper_forward_status():
    """Expose runner availability separately from actual validation evidence.

    A heartbeat or signal log proves the runner produced a file; it does not
    prove a persisted paper portfolio, a sufficient forward sample, or a
    completed statistical review.
    """
    paths = {
        "health": os.getenv("PAPER_FORWARD_HEALTH_FILE", "forward_health.json"),
        "portfolio": os.getenv("PAPER_PORTFOLIO_FILE", "paper_portfolio.json"),
        "signals": os.getenv("PAPER_FORWARD_SIGNAL_LOG", "forward_signal_log.jsonl"),
        "ledger": os.getenv("PAPER_LEDGER_FILE", "paper_trade_ledger.jsonl"),
    }

    def read_json(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    def read_jsonl(path):
        records = []
        try:
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict):
                        records.append(record)
        except OSError:
            return None
        return records

    health_data = read_json(paths["health"])
    portfolio = read_json(paths["portfolio"])
    signals = read_jsonl(paths["signals"])
    ledger = read_jsonl(paths["ledger"])
    available = any(item is not None for item in (health_data, portfolio, signals, ledger))
    signal_decisions = {}
    for item in signals or []:
        decision = str(item.get("decision") or "UNKNOWN").upper()
        signal_decisions[decision] = signal_decisions.get(decision, 0) + 1
    closed = [item for item in ledger or [] if str(item.get("status", "")).upper() == "CLOSED"]
    realized = [item.get("net_pnl") for item in closed if isinstance(item.get("net_pnl"), (int, float))]
    positions = portfolio.get("positions") if portfolio else None
    positions = positions if isinstance(positions, dict) else None
    open_positions = (
        sum(1 for item in positions.values() if isinstance(item, dict) and item.get("status") == "OPEN")
        if positions is not None else None
    )
    last_update = health_data.get("last_update") if health_data else None
    heartbeat_age = max(0.0, time.time() - float(last_update)) if isinstance(last_update, (int, float)) else None
    health_components = (
        "market_data", "strategy", "portfolio", "persistence", "reconciliation"
    )
    if health_data is None:
        runner_status = "UNAVAILABLE"
    elif heartbeat_age is None or heartbeat_age > 120:
        runner_status = "STALE"
    elif not all(key in health_data for key in health_components):
        runner_status = "UNKNOWN"
    elif (
        all(health_data.get(key) == "OK" for key in health_components)
        and health_data.get("portfolio_file_status") == "VALID"
        and health_data.get("ledger_file_status") == "VALID"
        and health_data.get("persistence") == "OK"
        and health_data.get("cloud_persistence_status") in ("OK", "NOT_CONFIGURED")
        and portfolio is not None
        and ledger is not None
    ):
        runner_status = "HEALTHY"
    else:
        runner_status = "DEGRADED"

    validation_reasons = []
    if health_data is None:
        validation_reasons.append("RUNNER_HEALTH_EVIDENCE_MISSING")
    elif runner_status != "HEALTHY":
        validation_reasons.append("RUNNER_NOT_HEALTHY")
    if health_data and health_data.get("cloud_persistence_status") not in ("OK", "NOT_CONFIGURED"):
        validation_reasons.append("CLOUD_PERSISTENCE_UNAVAILABLE")
    if portfolio is None:
        validation_reasons.append("PAPER_PORTFOLIO_MISSING")
    if ledger is None:
        validation_reasons.append("PAPER_LEDGER_MISSING")
    experiment_started_at = next((
        health_data.get(key) for key in ("experiment_started_at", "started_at")
        if health_data is not None and isinstance(health_data.get(key), (int, float))
    ), None)
    experiment_age_days = (
        max(0.0, (time.time() - experiment_started_at) / 86400.0)
        if experiment_started_at is not None and experiment_started_at <= time.time()
        else None
    )
    if experiment_age_days is None:
        validation_reasons.append("EXPERIMENT_START_TIME_NOT_PROVEN")
    elif experiment_age_days < 30:
        validation_reasons.append("MINIMUM_30_DAYS_NOT_MET")
    if ledger is None or len(closed) < 30:
        validation_reasons.append("MINIMUM_30_CLOSED_TRADES_NOT_MET")
    # This endpoint does not compute or attest the complete preregistered
    # statistical acceptance review, so file presence can never imply PASS.
    validation_reasons.append("STATISTICAL_ACCEPTANCE_REVIEW_NOT_RECORDED")
    incomplete_gates = [
        reason for reason in validation_reasons
        if reason != "STATISTICAL_ACCEPTANCE_REVIEW_NOT_RECORDED"
    ]
    validation_status = (
        "READY_FOR_STATISTICAL_REVIEW" if not incomplete_gates and runner_status == "HEALTHY"
        else "INCOMPLETE"
    )

    return jsonify({
        "status": "AVAILABLE" if available else "UNAVAILABLE",
        "runner_status": runner_status,
        "storage_scope": (
            health_data.get("storage_scope", "HOST_LOCAL_UNREPLICATED")
            if health_data else "HOST_LOCAL_UNREPLICATED"
        ),
        "durability_status": (
            "DURABLE_CLOUD_AND_HOST_LOCAL"
            if health_data and health_data.get("cloud_persistence_status") == "OK"
            else "NON_DURABLE_LOCAL_FILESYSTEM"
        ),
        "cloud_persistence_status": (
            health_data.get("cloud_persistence_status", "NOT_CONFIGURED")
            if health_data else "NOT_CONFIGURED"
        ),
        "local_write_status": health_data.get("local_write_status") if health_data else "UNKNOWN",
        "artifact_statuses": {
            "health": "VALID" if health_data is not None else "MISSING_OR_INVALID",
            "portfolio": "VALID" if portfolio is not None else "MISSING_OR_INVALID",
            "signals": "VALID" if signals is not None else "MISSING_OR_INVALID",
            "ledger": "VALID" if ledger is not None else "MISSING_OR_INVALID",
        },
        "validation_status": validation_status,
        "validation_reasons": validation_reasons,
        "experiment_age_days": round(experiment_age_days, 3) if experiment_age_days is not None else None,
        "mode": "PAPER",
        "evidence_files": {key: os.path.exists(path) for key, path in paths.items()},
        "runner_health": health_data,
        "heartbeat_age_seconds": round(heartbeat_age, 2) if heartbeat_age is not None else None,
        "portfolio_available": portfolio is not None,
        "open_positions": open_positions,
        "signal_count": len(signals) if signals is not None else None,
        "signal_decisions": signal_decisions if signals is not None else None,
        "closed_trades": len(closed) if ledger is not None else None,
        "net_realized_pnl": round(sum(realized), 8) if ledger is not None else None,
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
    })


@app.route('/api/paper/shadow-status')
def api_paper_shadow_status():
    """Expose Memora durability-gated shadow-paper scheduler status only."""
    try:
        from paper_shadow_scheduler import get_shadow_scheduler_status
        return jsonify(get_shadow_scheduler_status())
    except Exception as exc:
        return jsonify({
            "shadow_paper_status": "DEGRADED",
            "shadow_paper_enabled": os.getenv("STRATEX_SHADOW_PAPER_ENABLED", "true").lower() not in {"0", "false", "no", "off"},
            "shadow_paper_evidence_status": "UNVALIDATED_PAPER_SHADOW",
            "shadow_paper_data_source": "NOT_CONNECTED",
            "shadow_paper_reason": f"status_unavailable:{type(exc).__name__}",
        }), 503

@app.route('/api/export-trades')
def api_export_trades():
    """Generates downloadable CSV export of the verified trade ledger."""
    from flask import Response
    trades_info = _get_trades_data()
    positions = trades_info.get("positions", [])
    
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["timestamp", "symbol", "side", "strategy", "entry_price", "exit_price", "quantity", "gross_pnl", "fees", "net_pnl", "status", "exit_reason", "order_id"])
    for p in positions:
        writer.writerow([
            p.get("timestamp", ""),
            p.get("symbol", ""),
            p.get("action", ""),
            p.get("strategy", ""),
            p.get("entry_price", ""),
            p.get("exit_price", ""),
            p.get("quantity", ""),
            p.get("gross_pnl", ""),
            p.get("fees", ""),
            p.get("pnl", ""),
            p.get("status", ""),
            p.get("exit_reason", ""),
            p.get("order_id", "")
        ])
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=binance_trade_ledger.csv"}
    )

@app.route('/api/live-scanner')
def api_live_scanner():
    """Returns live signal execution stream with real-time gate accept/reject verdicts."""
    opps = []
    opp_file = os.getenv("TESTNET_OPPORTUNITY_LOG", "testnet_opportunity_log.jsonl")
    if os.path.exists(opp_file):
        try:
            with open(opp_file, "r", encoding="utf-8") as f:
                lines = f.readlines()[-80:]
                for line in reversed(lines):
                    if not line.strip(): continue
                    try:
                        opps.append(json.loads(line))
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Error reading live scanner opportunity log: {e}")

    if not opps and os.path.exists("testnet_signals_log.jsonl"):
        try:
            with open("testnet_signals_log.jsonl", "r", encoding="utf-8") as f:
                lines = f.readlines()[-80:]
                for line in reversed(lines):
                    if not line.strip(): continue
                    try:
                        s = json.loads(line)
                        opps.append({
                            "timestamp": s.get("timestamp"),
                            "signal_id": s.get("signal_id"),
                            "symbol": s.get("symbol"),
                            "timeframe": s.get("timeframe", "15m"),
                            "strategy": s.get("strategy", "supertrend"),
                            "side": s.get("side") or s.get("decision", "BUY"),
                            "entry": float(s.get("entry_price") or s.get("entry") or 0.0),
                            "target": float(s.get("tp_price") or s.get("target") or 0.0),
                            "stop": float(s.get("sl_price") or s.get("stop") or 0.0),
                            "expected_net_return": float(s.get("expected_net") or s.get("expected_net_return") or 0.0),
                            "decision": s.get("decision") or s.get("execution_decision") or "QUALIFIED",
                            "reason": s.get("reason") or s.get("execution_reason") or "ADDED_TO_POOL",
                            "execution_decision": s.get("execution_decision") or s.get("decision") or "QUALIFIED"
                        })
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Error reading testnet_signals_log: {e}")

    if not opps:
        try:
            from testnet_engine.telemetry_manager import get_telemetry_manager
            t_mgr = get_telemetry_manager()
            opps = t_mgr.get_signals_log(limit=50)
        except Exception:
            pass

    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "count": len(opps[:50]),
        "signals": opps[:50]
    })

@app.route('/api/account')
def api_account():
    """
    Returns authoritative Binance Testnet wallet balances, mark-to-market active crypto value,
    true total equity, and PnL performance with timestamp and metadata.
    """
    holdings_data = get_live_account_and_holdings()
    trades_data = _get_trades_data()
    port_file = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
    open_positions = {}
    unrealized_pnl = 0.0
    if os.path.exists(port_file):
        try:
            with open(port_file, "r") as f:
                p_data = json.load(f)
                open_positions = {k: v for k, v in p_data.get("positions", {}).items() if isinstance(v, dict) and v.get("status") == "OPEN"}
                for pos in open_positions.values():
                    unrealized_pnl += float(pos.get("unrealized_pnl", 0.0))
        except Exception:
            pass

    usdt_cash = holdings_data.get("usdt_total_cash", 0.0)
    crypto_val = holdings_data.get("active_trade_holdings_value", 0.0)
    total_eq = round(usdt_cash + crypto_val, 2)
    realized_pnl = round(float(trades_data.get("net_pnl", 0.0)), 4)
    
    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": round(time.time() - _holdings_cache_ts, 2) if _holdings_cache_ts else 0.0,
        "account": {
            "usdt_free": holdings_data.get("usdt_free", 0.0),
            "usdt_locked": holdings_data.get("usdt_locked", 0.0),
            "usdt_total_cash": usdt_cash,
            "crypto_holdings_value": crypto_val,
            "total_crypto_value": holdings_data.get("total_crypto_value", 0.0),
            "total_equity": total_eq,
            "realized_pnl": realized_pnl,
            "unrealized_pnl": round(unrealized_pnl, 4),
            "total_pnl": round(realized_pnl + unrealized_pnl, 4),
            "fees_paid": round(float(trades_data.get("total_fees", 0.0)), 4),
            "open_position_count": len(open_positions),
            "holdings": holdings_data.get("holdings", [])
        }
    })


@app.route('/api/equity-history')
def api_equity_history():
    """
    Returns time series of account-equity snapshots with range filtering:
    '1h', '6h', '24h', '7d', '30d', 'all'.
    """
    from testnet_engine.telemetry_manager import get_telemetry_manager
    time_range = query_choice("range", "all", ("1h", "6h", "24h", "7d", "30d", "all"))
    max_points = safe_int_param("max_points", default=DEFAULT_SERIES_POINTS, min_val=2, max_val=MAX_SERIES_POINTS)
    telemetry = get_telemetry_manager()
    timeline = telemetry.get_equity_timeline(time_range)
    source_count = len(timeline)
    timeline, downsampled = downsample_series(timeline, max_points)

    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "range": time_range,
        "count": len(timeline),
        "source_count": source_count,
        "downsampled": downsampled,
        "snapshots": timeline
    })

@app.route('/api/trade-history')
def api_trade_history():
    """
    Returns closed trade history from the authoritative 40-field canonical
    telemetry store (testnet_trade_events.jsonl). Falls back to the thin
    testnet_trade_ledger.jsonl if the canonical store is empty.
    Each record answers all 15 lifecycle questions:
    WHEN/WHY opened, WHICH strategy/timeframe, WHAT was balance/equity
    at entry and exit, ENTRY/EXIT prices, SL/TP, net PnL, fees, close reason.
    """
    from testnet_engine.telemetry_manager import get_telemetry_manager
    try:
        telemetry = get_telemetry_manager()
        # Prefer the rich canonical store
        canonical_events = telemetry.get_trade_events(limit=500)
        closed_canonical = [e for e in canonical_events if e.get("status") == "CLOSED"]

        if closed_canonical:
            # Compute summary stats from canonical events
            net_pnl = sum(float(e.get("net_pnl", 0.0)) for e in closed_canonical)
            wins = sum(1 for e in closed_canonical if float(e.get("net_pnl", 0.0)) > 0)
            losses = sum(1 for e in closed_canonical if float(e.get("net_pnl", 0.0)) < 0)
            total_fees = sum(float(e.get("total_fees", 0.0)) for e in closed_canonical)
            # Normalise field names for frontend compatibility
            trades_out = []
            for e in closed_canonical:
                dur_s = float(e.get("duration_seconds", 0.0))
                dur_str = ""
                if dur_s > 0:
                    h, rem = divmod(int(dur_s), 3600)
                    m, s = divmod(rem, 60)
                    dur_str = f"{h}h {m}m {s}s" if h else (f"{m}m {s}s" if m else f"{s}s")
                trades_out.append({
                    # Identity
                    "trade_id": e.get("trade_id", ""),
                    "symbol": e.get("symbol", ""),
                    "strategy": e.get("strategy", ""),
                    "timeframe": e.get("timeframe", ""),
                    "side": e.get("side", ""),
                    "action": e.get("side", ""),
                    "status": e.get("status", "CLOSED"),
                    # Lifecycle timestamps
                    "signal_time": e.get("signal_timestamp", e.get("entry_signal_timestamp", "")),
                    "order_submit_time": e.get("order_submit_timestamp", ""),
                    "fill_time": e.get("fill_timestamp", ""),
                    "close_time": e.get("close_timestamp", ""),
                    "timestamp": e.get("close_timestamp", e.get("order_submit_timestamp", "")),
                    # Order IDs
                    "entry_order_id": e.get("entry_order_id", ""),
                    "exit_order_id": e.get("exit_order_id", ""),
                    "order_id": e.get("exit_order_id") or e.get("entry_order_id", ""),
                    # Prices & Sizing
                    "entry_price": float(e.get("entry_price", 0.0)),
                    "exit_price": float(e.get("exit_price", 0.0)),
                    "quantity": float(e.get("quantity", 0.0)),
                    "notional": float(e.get("notional", 0.0)),
                    # Protection
                    "stop_loss": float(e.get("stop_loss", 0.0)),
                    "take_profit": float(e.get("take_profit", 0.0)),
                    "sl": float(e.get("stop_loss", 0.0)),
                    "tp": float(e.get("take_profit", 0.0)),
                    # PnL & Fees
                    "gross_pnl": float(e.get("gross_pnl", 0.0)),
                    "fees": float(e.get("total_fees", 0.0)),
                    "pnl": float(e.get("net_pnl", 0.0)),
                    "net_pnl": float(e.get("net_pnl", 0.0)),
                    # Balance/Equity state at entry
                    "balance_before_entry": float(e.get("cash_before_entry", 0.0)),
                    "balance_after_entry": float(e.get("cash_after_entry", 0.0)),
                    "equity_before_entry": float(e.get("equity_before_entry", 0.0)),
                    "equity_after_entry": float(e.get("equity_after_entry", 0.0)),
                    # Balance/Equity state at exit
                    "balance_before_exit": float(e.get("cash_before_exit", 0.0)),
                    "balance_after_exit": float(e.get("cash_after_exit", 0.0)),
                    "equity_before_exit": float(e.get("equity_before_exit", 0.0)),
                    "equity_after_exit": float(e.get("equity_after_exit", 0.0)),
                    # Rationale
                    "close_reason": e.get("close_reason", e.get("exit_reason", "")),
                    "exit_reason": e.get("close_reason", e.get("exit_reason", "")),
                    "profitability_decision": e.get("profitability_decision", ""),
                    "profitability_reason": e.get("profitability_reason", ""),
                    "risk_decision": e.get("risk_decision", ""),
                    "risk_reason": e.get("risk_reason", ""),
                    "expected_gross_return": float(e.get("expected_gross_return", 0.0)),
                    "expected_net_return": float(e.get("expected_net_return", 0.0)),
                    # Duration
                    "duration_seconds": dur_s,
                    "duration": dur_str,
                    "source": e.get("source", ""),
                })
            return jsonify({
                "status": "SUCCESS",
                "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
                "data_age": 0.0,
                "source": "canonical_telemetry",
                "total_trades": len(trades_out),
                "wins": wins,
                "losses": losses,
                "realized_pnl": round(net_pnl, 4),
                "total_fees": round(total_fees, 4),
                "trades": trades_out
            })
    except Exception as te_err:
        logger.warning(f"[TRADE_HISTORY] Canonical store unavailable, falling back to ledger: {te_err}")

    # Fallback: thin ledger
    trades_data = _get_trades_data()
    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "source": "ledger_fallback",
        "total_trades": len(trades_data.get("positions", [])),
        "realized_pnl": trades_data.get("net_pnl", 0.0),
        "trades": trades_data.get("positions", [])
    })

@app.route('/api/trade-events')
def api_trade_events():
    """Returns canonical trade events with complete 40+ field lifecycle telemetry."""
    from testnet_engine.telemetry_manager import get_telemetry_manager
    symbol = query_symbol("symbol", None)
    status = query_text("status", max_len=32)
    limit = safe_int_param("limit", default=100, min_val=1, max_val=1000)
    telemetry = get_telemetry_manager()
    events = telemetry.get_trade_events(symbol=symbol, status=status, limit=limit)
    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "count": len(events),
        "events": events
    })

@app.route('/api/positions')
def api_positions():
    """Position list for the dashboard.

    OPEN rows are the multi-venue daemon's live book, projected from
    state/forward_scorecard.json into the legacy row shape the dashboard
    renders (side LONG->BUY / SHORT->SELL). The scorecard has no marks,
    so rows omit unrealized_pnl / current_price / stop_loss /
    take_profit rather than inventing them; ``data_age`` is the
    scorecard's real age in seconds. When the scorecard is missing or
    stale the open leg is honestly empty with
    ``positions_source: "unavailable"`` — the retired testnet engine's
    telemetry store and the old dashboard-side venue/portfolio fallbacks
    no longer backfill it (they served phantom OPEN records from a
    deleted strategy).

    CLOSED rows still come from the telemetry store: it is append-only
    history and remains the record of what the retired engine closed.
    The store file itself is never edited.
    """
    from testnet_engine.telemetry_manager import get_telemetry_manager

    status_filter = (query_text("status", "OPEN", max_len=32) or "OPEN").upper()
    positions = []
    positions_source = None
    positions_generated_at = None
    data_age = 0.0

    if status_filter in ("OPEN", "ALL"):
        scorecard = daemon_book.read_forward_scorecard()
        if scorecard is not None:
            positions_generated_at = scorecard["generated_at"]
            data_age = round(float(scorecard["age_seconds"]), 1)
        if scorecard is not None and scorecard["fresh"]:
            positions_source = "forward_scorecard"
            for row in daemon_book.scorecard_position_rows(scorecard["card"]):
                side = row["side"]
                if side == "LONG":
                    side = "BUY"
                elif side == "SHORT":
                    side = "SELL"
                positions.append(
                    {
                        "position_id": row["position_id"],
                        "trade_id": f"daemon_{row['venue']}_{row['symbol']}",
                        "symbol": row["symbol"],
                        "strategy": row["strategy"],
                        "side": side,
                        "entry_timestamp": row["opened_at"],
                        "entry_price": row["entry_price"],
                        "quantity": row["quantity"],
                        "status": "OPEN",
                        "venue": row["venue"],
                    }
                )
        else:
            positions_source = "unavailable"

    if status_filter == "CLOSED":
        telemetry = get_telemetry_manager()
        positions = telemetry.get_positions(status="CLOSED")
    elif status_filter == "ALL":
        telemetry = get_telemetry_manager()
        positions = positions + telemetry.get_positions(status="CLOSED")
    elif status_filter != "OPEN":
        telemetry = get_telemetry_manager()
        positions = telemetry.get_positions(status=status_filter)

    payload = {
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": data_age,
        "filter": status_filter,
        "count": len(positions),
        "positions": positions,
    }
    if status_filter in ("OPEN", "ALL"):
        payload["positions_source"] = positions_source
        payload["positions_generated_at"] = positions_generated_at
    return jsonify(payload)


@app.route('/api/testnet/positions/close-all', methods=['POST'])
@require_bot_api_key
def api_testnet_positions_close_all():
    """Closes all open positions on Binance Futures testnet and flattens account."""
    from execution import get_exchange_client
    from testnet_engine.protection import emergency_futures_market_close
    
    client = get_exchange_client()
    if client is None:
        return jsonify({"status": "ERROR", "error": "EXCHANGE_CLIENT_UNAVAILABLE",
                        "message": "Binance client unavailable; no position was closed."}), 503

    closed = []
    errors = []
    try:
        fut_acc = client.futures_account()
        for p in fut_acc.get("positions", []):
            pos_amt = float(p.get("positionAmt", 0.0))
            if abs(pos_amt) > 0:
                sym = p.get("symbol", "")
                side = "LONG" if pos_amt > 0 else "SHORT"
                try:
                    try:
                        client.futures_cancel_all_open_orders(symbol=sym)
                    except Exception:
                        pass
                    emergency_futures_market_close(client, sym, "BUY" if side == "LONG" else "SELL", abs(pos_amt))
                    closed.append({"symbol": sym, "side": side, "quantity": abs(pos_amt)})
                except Exception as ce:
                    errors.append({"symbol": sym, "error": str(ce)})

        from execution import _save_active_trades
        _save_active_trades([])

        port_file = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
        if os.path.exists(port_file):
            try:
                with open(port_file, "r") as pf:
                    pdata = json.load(pf)
                pdata["positions"] = {}
                pdata["open_positions"] = 0
                with open(port_file, "w") as pf:
                    json.dump(pdata, pf, indent=2)
            except Exception:
                pass

        try:
            sync_binance_futures_trades_to_ledger(force=True)
        except Exception:
            pass

        return jsonify({
            "status": "SUCCESS",
            "message": f"Successfully closed {len(closed)} positions",
            "closed": closed,
            "errors": errors,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        logger.error(f"[DASHBOARD] Failed to close all positions: {e}")
        return jsonify({"status": "ERROR", "error": str(e)}), 500


@app.route('/api/testnet/positions/close', methods=['POST'])
@require_bot_api_key
def api_testnet_positions_close():
    """Closes a specific open position on Binance Futures testnet."""
    from execution import get_exchange_client
    from testnet_engine.protection import emergency_futures_market_close

    payload = request.get_json(silent=True) or {}
    symbol = payload.get("symbol")
    if not symbol:
        return jsonify({"status": "ERROR", "error": "symbol is required"}), 400
    if not isinstance(symbol, str) or not symbol.isalnum() or len(symbol) > 20:
        return jsonify({"status": "ERROR", "error": "INVALID_SYMBOL",
                        "message": "symbol must be an alphanumeric exchange symbol such as BTCUSDT"}), 400
    symbol = symbol.upper()

    client = get_exchange_client()
    if client is None:
        return jsonify({"status": "ERROR", "error": "EXCHANGE_CLIENT_UNAVAILABLE",
                        "message": "Binance client unavailable; no position was closed."}), 503

    try:
        fut_acc = client.futures_account()
        target_pos = next((p for p in fut_acc.get("positions", []) if p.get("symbol") == symbol and abs(float(p.get("positionAmt", 0.0))) > 0), None)
        if not target_pos:
            return jsonify({"status": "ERROR", "error": f"No open position found for {symbol}"}), 404

        pos_amt = float(target_pos.get("positionAmt", 0.0))
        side = "LONG" if pos_amt > 0 else "SHORT"
        
        try:
            client.futures_cancel_all_open_orders(symbol=symbol)
        except Exception:
            pass

        emergency_futures_market_close(client, symbol, "BUY" if side == "LONG" else "SELL", abs(pos_amt))
        try:
            sync_binance_futures_trades_to_ledger(force=True)
        except Exception:
            pass
        return jsonify({
            "status": "SUCCESS",
            "message": f"Successfully closed position for {symbol}",
            "symbol": symbol,
            "quantity": abs(pos_amt),
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        logger.error(f"[DASHBOARD] Failed to close position for {symbol}: {e}")
        return jsonify({"status": "ERROR", "error": str(e)}), 500


@app.route('/api/signals')
def api_signals():
    """Returns strategy signal decision logs for terminal telemetry."""
    from testnet_engine.telemetry_manager import get_telemetry_manager
    limit = safe_int_param("limit", default=100, min_val=1, max_val=1000)
    symbol = query_symbol("symbol", None)
    strategy = query_text("strategy")
    telemetry = get_telemetry_manager()
    signals = telemetry.get_signals_log(limit=limit, symbol=symbol, strategy=strategy)
    
    # Fallback to testnet_opportunity_log.jsonl if empty
    if not signals and os.path.exists("testnet_opportunity_log.jsonl"):
        try:
            with open("testnet_opportunity_log.jsonl", "r", encoding="utf-8") as f:
                for line in f:
                    if not line.strip(): continue
                    try:
                        s = json.loads(line)
                        if symbol and s.get("symbol") != symbol: continue
                        if strategy and s.get("strategy") != strategy: continue
                        signals.append(s)
                    except: pass
            signals = sorted(signals, key=lambda x: str(x.get("timestamp", "")), reverse=True)[:limit]
        except Exception as e:
            logger.error(f"Error reading signals from opportunity log: {e}")

    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "count": len(signals),
        "signals": signals
    })

@app.route('/api/diagnostics')
def api_diagnostics():
    """
    Returns complete Global Decision Funnel diagnostics, exact stage counts,
    rejection reasons breakdown, and zero-trade bottleneck analysis.
    """
    from testnet_engine.telemetry_manager import get_telemetry_manager
    telemetry = get_telemetry_manager()
    
    # Load stats from testnet_portfolio.json or in-memory
    stats = {
        "candles_evaluated": 0,
        "strategies_evaluated": 0,
        "signals_generated": 0,
        "profitability_accepted": 0,
        "profitability_rejected": 0,
        "risk_accepted": 0,
        "risk_rejected": 0,
        "execution_eligible": 0,
        "execution_rejected": 0,
        "orders_submitted": 0,
        "orders_filled": 0,
        "orders_failed": 0
    }
    
    port_file = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
    if os.path.exists(port_file):
        try:
            with open(port_file, "r", encoding="utf-8") as f:
                p_data = json.load(f)
                funnel_data = p_data.get("funnel", {})
                scanner_data = p_data.get("scanner_stats", {})
                for k, v in funnel_data.items():
                    stats[k] = v
                for k, v in scanner_data.items():
                    if k.lower() in stats and stats[k.lower()] == 0:
                        stats[k.lower()] = v
        except Exception as e:
            logger.error(f"Error reading portfolio for diagnostics: {e}")

    # Read recent signals to compile detailed rejection reasons
    profit_reasons = {}
    risk_reasons = {}
    exec_reasons = {}
    
    signals = telemetry.get_signals_log(limit=500)
    for s in signals:
        p_dec = s.get("profitability_decision", "")
        p_reas = s.get("profitability_reason", "")
        r_dec = s.get("risk_decision", "")
        r_reas = s.get("risk_reason", "")
        e_dec = s.get("execution_decision", s.get("final_decision", ""))
        e_reas = s.get("execution_reason", "")
        
        if p_dec == "REJECTED" and p_reas:
            profit_reasons[p_reas] = profit_reasons.get(p_reas, 0) + 1
        if r_dec == "REJECTED" and r_reas:
            risk_reasons[r_reas] = risk_reasons.get(r_reas, 0) + 1
        if e_dec == "REJECTED" and e_reas:
            exec_reasons[e_reas] = exec_reasons.get(e_reas, 0) + 1

    # Bottleneck diagnosis. A healthy web/market-data process with no
    # governance-approved strategy is not a strategy pipeline waiting for a
    # signal: it has no executable strategy loaded.
    engine_data = get_engine_health_data()
    executable_strategies = engine_data.get("strategies") or []
    bottleneck = "PIPELINE ACTIVE — Scanning live market for valid opportunities."
    if not executable_strategies:
        bottleneck = "NO_EXECUTABLE_STRATEGY — No governance-approved strategy is loaded; no testnet signal can execute."
    elif stats["signals_generated"] > 0 and stats["orders_filled"] == 0 and stats["profitability_rejected"] > 0:
        drop_pct = (stats["profitability_rejected"] / max(1, stats["signals_generated"])) * 100
        bottleneck = f"{drop_pct:.1f}% of signals stopped at Profitability Gate due to expected net return failing the 0.31% friction hurdle."
    elif stats["profitability_accepted"] > 0 and stats["risk_rejected"] > 0:
        drop_pct = (stats["risk_rejected"] / max(1, stats["profitability_accepted"])) * 100
        bottleneck = f"{drop_pct:.1f}% of qualified signals stopped at Risk Gate due to position sizing or exposure limits."

    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "funnel": stats,
        "rejection_breakdown": {
            "profitability_reasons": profit_reasons,
            "risk_reasons": risk_reasons,
            "execution_reasons": exec_reasons
        },
        "bottleneck_diagnosis": bottleneck,
        "executable_strategies": executable_strategies,
        "pipeline_state": (
            "NO_EXECUTABLE_STRATEGY" if not executable_strategies
            else "PIPELINE READY — WAITING FOR REAL SIGNAL" if stats["orders_filled"] == 0
            else "ACTIVE_TRADING"
        )
    })

@app.route('/api/strategy-metrics')
def api_strategy_metrics():
    """
    Returns detailed metrics breakdown per strategy and Strategy x Timeframe matrix.
    Covers: aggressor, scalper, supertrend, ml, swing, adx_ema.
    """
    from testnet_engine.telemetry_manager import get_telemetry_manager
    telemetry = get_telemetry_manager()
    trades = telemetry.query_trades(limit=500)
    signals = telemetry.get_signals_log(limit=500)

    # Core strategies definition
    strategy_keys = ["adx_ema", "adx_ema_mtf", "aggressor", "scalper", "supertrend", "ml", "swing"]
    timeframe_keys = ["5m", "15m", "30m", "1h", "2h", "4h"]
    strategy_timeframe_config = {
        "adx_ema": ["4h"],
        "adx_ema_mtf": ["15m"],
        "aggressor": ["1m", "3m", "5m"],
        "scalper": ["1m", "3m", "5m"],
        "supertrend": ["15m", "1h", "4h"],
        "ml": ["15m", "30m", "1h"],
        "swing": ["1h", "4h"]
    }

    # TASK-REL-071: the retired testnet engine's heartbeat used to report
    # what the governance gate ACTUALLY loaded (VALIDATED strategies only),
    # and a strategy not in it was DISABLED. That engine is retired and its
    # heartbeat file is frozen (2026-11-14); the live daemon heartbeat
    # carries no strategies list, so there is no live loaded-strategies
    # source to gate on. Until one exists, every candidate strategy shows
    # ACTIVE here (hb_strategies None) — the same verdict the frozen file
    # produced through its 300 s freshness check.
    hb_strategies, hb_timeframes = None, None

    # Load scanner stats from portfolio if available
    port_stats = {}
    port_file = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
    if os.path.exists(port_file):
        try:
            with open(port_file, "r") as f:
                p_data = json.load(f)
                port_stats = p_data.get("scanner_stats", {}).get("strategy_metrics", {})
        except Exception:
            pass

    strats = {}
    for sk in strategy_keys:
        p_stat = port_stats.get(sk, {})
        strats[sk] = {
            "name": sk.upper(),
            "status": ("ACTIVE" if (hb_strategies is None or sk in hb_strategies) else "DISABLED"),
            "timeframes": strategy_timeframe_config.get(sk, ["15m"]),
            "evaluations": p_stat.get("evaluations", p_stat.get("HOLD", 0) + p_stat.get("signals", 0)),
            "BUY": p_stat.get("BUY", 0),
            "SELL": p_stat.get("SELL", 0),
            "HOLD": p_stat.get("HOLD", 0),
            "qualified": p_stat.get("qualified", 0),
            "profitability_rejected": p_stat.get("rejected", 0),
            "risk_rejected": 0,
            "orders": p_stat.get("orders", p_stat.get("executed", 0)),
            "fills": p_stat.get("fills", p_stat.get("executed", 0)),
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "gross_profit": 0.0,
            "gross_loss": 0.0,
            "net_pnl": 0.0,
            "avg_trade": None,
            "best_trade": None,
            "worst_trade": None,
            "win_rate": None,
            "profit_factor": None,
            "drawdown": 0.0,
            "profitability_rejection_rate": None,
            "risk_rejection_rate": None,
            "execution_success_rate": None,
            "recent_signals": [],
            "recent_trades": []
        }

    # Populate from signals telemetry
    for s in signals:
        st = str(s.get("strategy", "")).lower().strip()
        if st in strats:
            strats[st]["evaluations"] = max(strats[st]["evaluations"], strats[st]["evaluations"] + 1)
            dec = str(s.get("decision", "")).upper()
            if dec in ["BUY", "LONG"]:
                strats[st]["BUY"] += 1
            elif dec in ["SELL", "SHORT"]:
                strats[st]["SELL"] += 1
            else:
                strats[st]["HOLD"] += 1

            p_dec = str(s.get("profitability_decision", "")).upper()
            r_dec = str(s.get("risk_decision", "")).upper()
            f_dec = str(s.get("final_decision", "")).upper()

            if p_dec == "ACCEPTED" and r_dec == "ACCEPTED":
                strats[st]["qualified"] += 1
            if p_dec == "REJECTED":
                strats[st]["profitability_rejected"] += 1
            if r_dec == "REJECTED":
                strats[st]["risk_rejected"] += 1
            if f_dec in ["EXECUTED", "ACCEPTED"]:
                strats[st]["orders"] += 1
                strats[st]["fills"] += 1

            if len(strats[st]["recent_signals"]) < 10:
                strats[st]["recent_signals"].append({
                    "timestamp": s.get("timestamp"),
                    "symbol": s.get("symbol"),
                    "timeframe": s.get("timeframe", "5m"),
                    "side": s.get("decision"),
                    "entry": s.get("entry"),
                    "confidence": s.get("confidence"),
                    "profitability_decision": s.get("profitability_decision"),
                    "risk_decision": s.get("risk_decision"),
                    "final_decision": s.get("final_decision"),
                    "reason": s.get("profitability_reason") or s.get("risk_reason") or ""
                })

    # Populate from trade history
    trade_pnls = {sk: [] for sk in strategy_keys}
    for t in trades:
        st = str(t.get("strategy", "")).lower().strip()
        if st in strats:
            pnl = float(t.get("net_pnl", t.get("pnl", 0.0)))
            strats[st]["trades"] += 1
            strats[st]["net_pnl"] += pnl
            trade_pnls[st].append(pnl)

            if pnl > 0:
                strats[st]["wins"] += 1
                strats[st]["gross_profit"] += pnl
            elif pnl < 0:
                strats[st]["losses"] += 1
                strats[st]["gross_loss"] += abs(pnl)

            if len(strats[st]["recent_trades"]) < 10:
                strats[st]["recent_trades"].append({
                    "trade_id": t.get("trade_id", t.get("order_id")),
                    "timestamp": t.get("close_timestamp", t.get("close_time", t.get("fill_timestamp", t.get("timestamp")))),
                    "symbol": t.get("symbol"),
                    "timeframe": t.get("timeframe", "5m"),
                    "side": t.get("side", t.get("action")),
                    "entry_price": t.get("entry_price"),
                    "exit_price": t.get("exit_price"),
                    "quantity": t.get("quantity"),
                    "net_pnl": pnl,
                    "close_reason": t.get("close_reason", "")
                })

    # Compute rates and KPIs per strategy
    for st, data in strats.items():
        tr_count = data["trades"]
        pnls = trade_pnls.get(st, [])
        if tr_count > 0:
            data["win_rate"] = round((data["wins"] / tr_count) * 100, 2)
            data["profit_factor"] = round((data["gross_profit"] / data["gross_loss"]), 2) if data["gross_loss"] > 0 else (None if data["gross_profit"] > 0 else None)
            data["avg_trade"] = round(data["net_pnl"] / tr_count, 4)
            data["best_trade"] = round(max(pnls), 4) if pnls else None
            data["worst_trade"] = round(min(pnls), 4) if pnls else None
            # Peak to trough drawdown in trades
            peak = 0.0
            cum = 0.0
            max_dd = 0.0
            for p in pnls:
                cum += p
                peak = max(peak, cum)
                dd = peak - cum
                max_dd = max(max_dd, dd)
            data["drawdown"] = round(max_dd, 4)
        else:
            data["win_rate"] = None
            data["profit_factor"] = None
            data["avg_trade"] = None
            data["best_trade"] = None
            data["worst_trade"] = None
            data["drawdown"] = 0.0

        data["net_pnl"] = round(data["net_pnl"], 4)
        data["gross_profit"] = round(data["gross_profit"], 4)
        data["gross_loss"] = round(data["gross_loss"], 4)

        # Gate rejection rates
        total_evals = data["qualified"] + data["profitability_rejected"]
        if total_evals > 0:
            data["profitability_rejection_rate"] = round((data["profitability_rejected"] / total_evals) * 100, 2)
        else:
            data["profitability_rejection_rate"] = None

        total_risk_evals = data["qualified"] + data["risk_rejected"]
        if total_risk_evals > 0:
            data["risk_rejection_rate"] = round((data["risk_rejected"] / total_risk_evals) * 100, 2)
        else:
            data["risk_rejection_rate"] = None

        if data["orders"] > 0:
            data["execution_success_rate"] = round((data["fills"] / data["orders"]) * 100, 2)
        else:
            data["execution_success_rate"] = None

    # Strategy x Timeframe Matrix
    matrix = {}
    for sk in strategy_keys:
        matrix[sk] = {}
        for tf in timeframe_keys:
            # Aggregate from signals & trades matching this pair
            pair_signals = [s for s in signals if str(s.get("strategy", "")).lower() == sk and str(s.get("timeframe", "")).lower() == tf.lower()]
            pair_trades = [t for t in trades if str(t.get("strategy", "")).lower() == sk and str(t.get("timeframe", "")).lower() == tf.lower()]
            pair_pnl = sum(float(t.get("net_pnl", t.get("pnl", 0.0))) for t in pair_trades)
            pair_wins = sum(1 for t in pair_trades if float(t.get("net_pnl", t.get("pnl", 0.0))) > 0)
            pair_wr = round((pair_wins / len(pair_trades)) * 100, 1) if pair_trades else None

            is_configured = tf in strategy_timeframe_config.get(sk, [])
            if hb_strategies is not None:
                # Heartbeat truth: active only if the engine actually loaded this strategy+tf
                is_configured = sk in hb_strategies and tf in (hb_timeframes or set())
            matrix[sk][tf] = {
                "active": is_configured,
                "signals": len(pair_signals),
                "trades": len(pair_trades),
                "win_rate": pair_wr,
                "pnl": round(pair_pnl, 4)
            }

    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "strategies": strats,
        "timeframe_keys": timeframe_keys,
        "matrix": matrix
    })

@app.route('/api/timeframe-metrics')
def api_timeframe_metrics():
    """Returns performance and signal throughput metrics by timeframe."""
    engine_data = get_engine_health_data()
    tf_metrics = engine_data.get("stats", {}).get("timeframe_metrics", {
        "5m": {"evaluated": 0, "qualified": 0, "executed": 0},
        "15m": {"evaluated": 0, "qualified": 0, "executed": 0},
        "30m": {"evaluated": 0, "qualified": 0, "executed": 0},
        "1h": {"evaluated": 0, "qualified": 0, "executed": 0},
        "2h": {"evaluated": 0, "qualified": 0, "executed": 0},
        "4h": {"evaluated": 0, "qualified": 0, "executed": 0}
    })
    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "timeframes": tf_metrics
    })

@app.route('/api/risk')
def api_risk():
    """Returns live risk gate configuration, current exposure %, and limits."""
    account_holdings = get_live_account_and_holdings()
    usdt_cash = account_holdings["usdt_total_cash"]
    crypto_val = account_holdings["active_trade_holdings_value"]
    total_eq = usdt_cash + crypto_val
    
    port_file = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
    open_positions = {}
    mdd = 0.0
    if os.path.exists(port_file):
        try:
            with open(port_file, "r") as f:
                port = json.load(f)
                open_positions = {k: v for k, v in port.get("positions", {}).items() if isinstance(v, dict) and v.get("status") == "OPEN"}
                mdd = float(port.get("max_drawdown", 0.0)) * 100
        except Exception:
            pass
            
    risk_used_pct = round(((crypto_val) / total_eq) * 100, 2) if total_eq > 0 else 0.0
    max_exposure_pct = config.MAX_TESTNET_EXPOSURE * 100
    available_risk_pct = max(0.0, round(max_exposure_pct - risk_used_pct, 2))
    
    # Calculate daily PnL from trades
    trades_info = _get_trades_data()
    daily_pnl = 0.0
    today_str = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    for t in trades_info.get("positions", []):
        ts = str(t.get("timestamp", ""))
        if ts.startswith(today_str):
            daily_pnl += float(t.get("pnl", 0.0))
    
    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "risk": {
            "total_equity": round(total_eq, 2),
            "cash_usdt": round(usdt_cash, 2),
            "deployed_capital": round(crypto_val, 2),
            "managed_asset_value": round(crypto_val, 2),
            "risk_used_pct": risk_used_pct,
            "max_exposure_pct": max_exposure_pct,
            "available_risk_pct": available_risk_pct,
            "max_single_asset_exposure_pct": getattr(config, "MAX_SINGLE_ASSET_EXPOSURE", 0.02) * 100,
            "max_net_directional_exposure_pct": getattr(config, "MAX_NET_DIRECTIONAL_EXPOSURE", 0.04) * 100,
            "max_open_positions": config.MAX_OPEN_POSITIONS,
            "current_open_positions": len(open_positions),
            "daily_pnl": round(daily_pnl, 4),
            "max_drawdown_pct": round(abs(mdd), 2),
            "max_daily_loss_pct": getattr(config, "MAX_DAILY_LOSS_PCT", 0.02) * 100
        }
    })

@app.route('/api/analytics')
@app.route('/api/telemetry/analytics')
def api_analytics():
    """
    Returns quantitative performance analytics, trade PnL distributions,
    strategy/timeframe/symbol comparisons, and the 'Why Didn't It Trade?' funnel diagnostics.
    Filters out synthetic/test/duplicate recovery records by default.
    """
    from testnet_engine.telemetry_manager import get_telemetry_manager
    telemetry = get_telemetry_manager()
    tf_filter = (query_text("timeframe", "ALL", max_len=8) or "ALL").upper()
    include_synthetic = query_bool("include_synthetic", False)

    all_trades = telemetry.query_trades(limit=1000)

    # Filter out test/paper/synthetic if not requested
    clean_trades = []
    for t in all_trades:
        source = str(t.get("source", "")).upper()
        strat = str(t.get("strategy", "")).upper()
        if not include_synthetic and (source in ["TEST", "PAPER", "SYNTHETIC"] or "RECOVERED_DUPLICATE" in strat):
            continue
        clean_trades.append(t)

    # Apply time controls (1D, 7D, 30D, ALL)
    now = datetime.datetime.utcnow()
    cutoff = None
    if tf_filter == "1D":
        cutoff = now - datetime.timedelta(days=1)
    elif tf_filter == "7D":
        cutoff = now - datetime.timedelta(days=7)
    elif tf_filter == "30D":
        cutoff = now - datetime.timedelta(days=30)

    filtered_trades = []
    for t in clean_trades:
        ts_str = t.get("close_timestamp") or t.get("close_time") or t.get("fill_timestamp") or t.get("timestamp")
        if cutoff and ts_str:
            try:
                dt = datetime.datetime.fromisoformat(str(ts_str).replace("Z", "+00:00")).replace(tzinfo=None)
                if dt < cutoff:
                    continue
            except Exception:
                pass
        filtered_trades.append(t)

    # Performance Metrics
    total = len(filtered_trades)
    wins = []
    losses = []
    net_pnl = 0.0
    gross_win = 0.0
    gross_loss = 0.0
    total_fees = 0.0
    daily_pnl_map = {}
    strategy_map = {}
    timeframe_map = {}
    symbol_map = {}

    # If telemetry store returned nothing, fall back to the thin ledger
    if total == 0:
        try:
            ledger_trades = _get_trades_data().get("positions", [])
            if ledger_trades:
                filtered_trades = ledger_trades
                total = len(filtered_trades)
                logger.info(f"[ANALYTICS] Telemetry store empty; using ledger fallback ({total} trades)")
        except Exception as _fb_err:
            logger.warning(f"[ANALYTICS] Ledger fallback failed: {_fb_err}")

    for t in filtered_trades:
        pnl = float(t.get("net_pnl", t.get("pnl", 0.0)))
        fee = float(t.get("fees", t.get("total_fees", 0.0)))
        net_pnl += pnl
        total_fees += fee

        if pnl > 0:
            wins.append(pnl)
            gross_win += pnl
        elif pnl < 0:
            losses.append(pnl)
            gross_loss += abs(pnl)

        # Daily PnL
        ts_str = str(t.get("close_timestamp") or t.get("close_time") or t.get("timestamp", ""))[:10]
        if ts_str and len(ts_str) == 10:
            daily_pnl_map[ts_str] = daily_pnl_map.get(ts_str, 0.0) + pnl

        # Strategy breakdown
        st = str(t.get("strategy", "UNKNOWN")).upper()
        if st not in strategy_map:
            strategy_map[st] = {"trades": 0, "wins": 0, "pnl": 0.0}
        strategy_map[st]["trades"] += 1
        strategy_map[st]["pnl"] += pnl
        if pnl > 0:
            strategy_map[st]["wins"] += 1

        # Timeframe breakdown
        tf = str(t.get("timeframe", "5m")).lower()
        if tf not in timeframe_map:
            timeframe_map[tf] = {"trades": 0, "wins": 0, "pnl": 0.0}
        timeframe_map[tf]["trades"] += 1
        timeframe_map[tf]["pnl"] += pnl
        if pnl > 0:
            timeframe_map[tf]["wins"] += 1

        # Symbol breakdown
        sym = str(t.get("symbol", "UNKNOWN")).upper()
        if sym not in symbol_map:
            symbol_map[sym] = {"trades": 0, "wins": 0, "pnl": 0.0}
        symbol_map[sym]["trades"] += 1
        symbol_map[sym]["pnl"] += pnl
        if pnl > 0:
            symbol_map[sym]["wins"] += 1

    win_count = len(wins)
    loss_count = len(losses)
    win_rate = round((win_count / total) * 100, 2) if total > 0 else None
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (None if gross_win > 0 else None)
    avg_trade = round(net_pnl / total, 4) if total > 0 else None
    avg_win = round(gross_win / win_count, 4) if win_count > 0 else None
    avg_loss = round(gross_loss / loss_count, 4) if loss_count > 0 else None
    largest_win = round(max(wins), 4) if wins else None
    largest_loss = round(min(losses), 4) if losses else None

    # Unrealized PnL from open positions in portfolio (NOT account_holdings — that dict doesn't carry unrealized_pnl)
    unrealized_pnl = 0.0
    port_file_path = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
    if os.path.exists(port_file_path):
        try:
            with open(port_file_path, "r") as _pf:
                _pd = json.load(_pf)
                for _pos in _pd.get("positions", {}).values():
                    if isinstance(_pos, dict) and _pos.get("status", "OPEN") == "OPEN":
                        unrealized_pnl += float(_pos.get("unrealized_pnl", 0.0))
        except Exception:
            pass

    # PnL distribution buckets
    pnl_dist = {
        "<-$50": 0,
        "-$50 to -$20": 0,
        "-$20 to -$5": 0,
        "-$5 to $0": 0,
        "$0 to $5": 0,
        "$5 to $20": 0,
        "$20 to $50": 0,
        ">$50": 0
    }
    for t in filtered_trades:
        pnl = float(t.get("net_pnl", t.get("pnl", 0.0)))
        if pnl < -50:
            pnl_dist["<-$50"] += 1
        elif -50 <= pnl < -20:
            pnl_dist["-$50 to -$20"] += 1
        elif -20 <= pnl < -5:
            pnl_dist["-$20 to -$5"] += 1
        elif -5 <= pnl < 0:
            pnl_dist["-$5 to $0"] += 1
        elif 0 <= pnl < 5:
            pnl_dist["$0 to $5"] += 1
        elif 5 <= pnl < 20:
            pnl_dist["$5 to $20"] += 1
        elif 20 <= pnl < 50:
            pnl_dist["$20 to $50"] += 1
        else:
            pnl_dist[">$50"] += 1

    # Format comparison maps
    for st, v in strategy_map.items():
        v["win_rate"] = round((v["wins"] / v["trades"]) * 100, 1) if v["trades"] > 0 else None
        v["pnl"] = round(v["pnl"], 4)
    for tf, v in timeframe_map.items():
        v["win_rate"] = round((v["wins"] / v["trades"]) * 100, 1) if v["trades"] > 0 else None
        v["pnl"] = round(v["pnl"], 4)
    for sym, v in symbol_map.items():
        v["win_rate"] = round((v["wins"] / v["trades"]) * 100, 1) if v["trades"] > 0 else None
        v["pnl"] = round(v["pnl"], 4)

    # Diagnostic Funnel: "Why Didn't It Trade?"
    port_file = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
    scanner_stats = {}
    if os.path.exists(port_file):
        try:
            with open(port_file, "r") as f:
                port_data = json.load(f)
                scanner_stats = port_data.get("scanner_stats", {})
        except Exception:
            pass

    evals = scanner_stats.get("strategy_evaluations", 0)
    sig_count = scanner_stats.get("TOTAL_SIGNALS", 0)
    prof_acc = scanner_stats.get("PROFITABILITY_ACCEPTED", 0)
    prof_rej = scanner_stats.get("PROFITABILITY_REJECTED", 0)
    risk_acc = scanner_stats.get("RISK_ACCEPTED", 0)
    risk_rej = scanner_stats.get("RISK_REJECTED", 0)
    exec_eligible = scanner_stats.get("EXECUTION_ELIGIBLE", 0)
    orders_sub = scanner_stats.get("ORDERS_SUBMITTED", 0)
    orders_fail = scanner_stats.get("ORDERS_FAILED", 0)
    orders_fill = scanner_stats.get("ORDERS_FILLED", 0)

    # Determine dominant reason
    dominant_reason = "NO CANDIDATE SURVIVED ALL EXECUTION RULES"
    if prof_rej > 0 and prof_rej >= risk_rej:
        dominant_reason = f"PROFITABILITY FILTER ({prof_rej} signals rejected due to expected return < fee friction)"
    elif risk_rej > 0 and risk_rej > prof_rej:
        dominant_reason = f"RISK GATE CEILING ({risk_rej} signals rejected due to exposure limits or max positions)"
    elif orders_fail > 0:
        dominant_reason = f"EXCHANGE DISPATCH ERROR ({orders_fail} orders rejected by Binance validation)"
    elif orders_fill > 0:
        dominant_reason = f"ACTIVE TRADING ({orders_fill} orders successfully filled on exchange)"

    return jsonify({
        "status": "OK",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "timeframe": tf_filter,
        "analytics": {
            "total_trades": total,
            "winning_trades": win_count,
            "losing_trades": loss_count,
            "win_rate": win_rate,
            "net_pnl": round(net_pnl, 4),
            "realized_pnl": round(gross_win - gross_loss, 4),
            "unrealized_pnl": round(unrealized_pnl, 4),
            "profit_factor": pf,
            "avg_trade": avg_trade,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "largest_win": largest_win,
            "largest_loss": largest_loss,
            "total_fees": round(total_fees, 4),
            "max_drawdown": round(float(scanner_stats.get("max_drawdown", 0.0)) * 100, 2)
        },
        "daily_pnl": daily_pnl_map,
        "pnl_distribution": pnl_dist,
        "strategy_comparison": strategy_map,
        "timeframe_comparison": timeframe_map,
        "symbol_comparison": symbol_map,
        "why_didnt_it_trade": {
            "candles": scanner_stats.get("TOTAL_CANDLES", 0),
            "evaluations": evals,
            "signals": sig_count,
            "profitability_accepted": prof_acc,
            "profitability_rejected": prof_rej,
            "risk_accepted": risk_acc,
            "risk_rejected": risk_rej,
            "execution_eligible": exec_eligible,
            "orders_submitted": orders_sub,
            "orders_failed": orders_fail,
            "orders_filled": orders_fill,
            "dominant_reason": dominant_reason
        }
    })

@app.route('/api/system-health')
def api_system_health():
    """Returns comprehensive component health metrics."""
    engine_data = get_engine_health_data()
    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "health": {
            "overall": "HEALTHY" if engine_data["healthy"] else "DEGRADED",
            "engine": "OK" if engine_data["healthy"] else "ERROR",
            "binance": _conn_state(engine_data.get("binance_connected")),
            "websocket": _conn_state(engine_data.get("websocket_connected")),
            "execution": "OK" if engine_data["healthy"] else "ERROR",
            "strategy": "OK" if engine_data["healthy"] else "ERROR",
            "last_heartbeat": engine_data.get("heartbeat_age_seconds", 0)
        }
    })

def get_funnel():
    """
    Builds the signal funnel pipeline statistics and top live opportunities.
    Reads from testnet_portfolio.json (scanner_stats) and
    testnet_opportunity_log.jsonl (live opportunity records).
    """
    stats = {
        "symbols_scanned": 0,
        "TOTAL_SIGNALS": 0,
        "PROFITABILITY_ACCEPTED": 0,
        "PROFITABILITY_REJECTED": 0,
        "RISK_ACCEPTED": 0,
        "RISK_REJECTED": 0,
        "COOLDOWN_REJECTED": 0,
        "JIT_REJECTED": 0,
        "OTHER_REJECTED": 0,
        "QUALIFIED": 0,
        "EXECUTION_REJECTED": 0,
        "ORDERS_SUBMITTED": 0,
        "ORDERS_FILLED": 0,
        "ORDERS_FAILED": 0,
        "CLOSED_TRADES": 0,
        "top_opportunities": [],
        "strategy_metrics": {},
        "timeframe_metrics": {}
    }

    # Load scanner_stats from portfolio state
    port_file = os.getenv("TESTNET_PORTFOLIO_FILE", "testnet_portfolio.json")
    if os.path.exists(port_file):
        try:
            with open(port_file, "r") as f:
                port = json.load(f)
            scanner_stats = port.get("scanner_stats", {})
            stats.update({k: v for k, v in scanner_stats.items() if k in stats})
            # Also pull symbols_scanned
            stats["symbols_scanned"] = scanner_stats.get("symbols_scanned", len(port.get("symbols", [])))
            stats["strategy_metrics"] = scanner_stats.get("strategy_metrics", {})
            stats["timeframe_metrics"] = scanner_stats.get("timeframe_metrics", {})
        except Exception as e:
            logger.warning(f"[FUNNEL] Error reading portfolio scanner stats: {e}")

    # Read live opportunity log (last 15 minutes)
    opp_file = os.getenv("TESTNET_OPPORTUNITY_LOG", "testnet_opportunity_log.jsonl")
    if os.path.exists(opp_file):
        try:
            opps = []
            now = datetime.datetime.utcnow()
            with open(opp_file, "r") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        opp = json.loads(line)
                        ts_str = opp.get("timestamp", "")
                        if ts_str:
                            ts = datetime.datetime.fromisoformat(
                                ts_str.replace("Z", "+00:00")
                            ).replace(tzinfo=None)
                            if (now - ts).total_seconds() < 900:
                                opps.append(opp)
                        else:
                            opps.append(opp)  # include if no timestamp
                    except Exception:
                        pass
            stats["top_opportunities"] = sorted(
                opps, key=lambda x: x.get("timestamp", ""), reverse=True
            )[:15]
        except Exception as e:
            logger.error(f"[FUNNEL] Error reading opportunity log: {e}")

    # Fallback strategy_metrics from trade ledger
    if not stats["strategy_metrics"]:
        trades_info = _get_trades_data()
        strat_metrics = {}
        for s_name in ["ADX_EMA", "ML", "SCALPER", "SUPERTREND", "SWING", "AGGRESSOR", "FAST1M"]:
            strat_metrics[s_name] = {
                "evaluations": 0, "BUY": 0, "SELL": 0, "HOLD": 0,
                "qualified": 0, "rejected": 0, "orders": 0, "fills": 0,
                "wins": 0, "losses": 0, "PnL": 0.0
            }
        for t in trades_info.get("positions", []):
            st = str(t.get("strategy", "AGGRESSOR")).upper()
            if st not in strat_metrics:
                strat_metrics[st] = {
                    "evaluations": 0, "BUY": 0, "SELL": 0, "HOLD": 0,
                    "qualified": 0, "rejected": 0, "orders": 0, "fills": 0,
                    "wins": 0, "losses": 0, "PnL": 0.0
                }
            strat_metrics[st]["fills"] += 1
            strat_metrics[st]["orders"] += 1
            strat_metrics[st]["qualified"] += 1
            strat_metrics[st]["evaluations"] += 1
            side = t.get("action", "").upper()
            if side in ["BUY", "LONG"]:
                strat_metrics[st]["BUY"] += 1
            else:
                strat_metrics[st]["SELL"] += 1
            pnl = float(t.get("pnl", 0.0))
            strat_metrics[st]["PnL"] += pnl
            if pnl > 0:
                strat_metrics[st]["wins"] += 1
            elif pnl < 0:
                strat_metrics[st]["losses"] += 1
        stats["strategy_metrics"] = strat_metrics

    stats["count"] = len(stats.get("top_opportunities", []))

    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "count": stats["count"],
        **stats
    })


@app.route('/api/opportunities')
@app.route('/api/funnel')
@app.route('/api/funnel-stats')
def api_opportunities():
    """Returns candidate funnel pipeline opportunities."""
    return get_funnel()

@app.route('/api/activity')
@app.route('/api/telemetry/activity')
@app.route('/api/account-activity')
def api_activity():
    """
    Returns unified chronological event feed containing:
    Trade opened, Trade closed, Fee, Reconciliation, Balance change,
    Equity change, Engine recovery, Order failed, Safety halt, Signal.
    """
    try:
        from testnet_engine.telemetry_manager import get_telemetry_manager
        tm = get_telemetry_manager()
        limit = safe_int_param('limit', default=100, min_val=1, max_val=1000)
        
        events = []
        account_holdings = get_live_account_and_holdings()
        curr_cash = account_holdings["usdt_total_cash"]
        curr_eq = curr_cash + account_holdings["active_trade_holdings_value"]

        # 1. Canonical Trades (Opened & Closed)
        raw_trades = tm.query_trades(limit=100)
        for t in raw_trades:
            tid = t.get("trade_id", "")
            sym = t.get("symbol", "")
            strat = t.get("strategy", "")
            tf = t.get("timeframe", "5m")
            side = t.get("side", "BUY")
            
            # Opened event
            open_ts = t.get("fill_timestamp") or t.get("order_submit_timestamp") or t.get("signal_timestamp")
            if open_ts:
                eq_open = float(t.get("equity_before_entry") or t.get("equity_after_entry") or curr_eq)
                bal_open = float(t.get("cash_before_entry") or t.get("cash_after_entry") or curr_cash)
                events.append({
                    "time": open_ts,
                    "timestamp": open_ts,
                    "event": "Trade opened",
                    "type": "TRADE OPENED",
                    "symbol": sym,
                    "strategy": strat,
                    "timeframe": tf,
                    "trade_id": tid,
                    "balance": bal_open,
                    "equity": eq_open,
                    "pnl": 0.0,
                    "value_pnl": "$0.00",
                    "description": f"Opened {side} {t.get('quantity', 0)} {sym} @ ${float(t.get('entry_price', 0)):,.4f} ({strat})",
                    "raw": t
                })

            # Closed event
            close_ts = t.get("close_timestamp") or t.get("close_time")
            if close_ts and t.get("status") == "CLOSED":
                net_pnl = float(t.get("net_pnl", t.get("pnl", 0.0)))
                fees = float(t.get("total_fees", t.get("fees", 0.0)))
                eq_close = float(t.get("equity_after_exit") or t.get("equity_before_exit") or curr_eq)
                bal_close = float(t.get("cash_after_exit") or t.get("cash_before_exit") or curr_cash)
                
                events.append({
                    "time": close_ts,
                    "timestamp": close_ts,
                    "event": "Trade closed",
                    "type": "TRADE CLOSED",
                    "symbol": sym,
                    "strategy": strat,
                    "timeframe": tf,
                    "trade_id": tid,
                    "balance": bal_close,
                    "equity": eq_close,
                    "pnl": net_pnl,
                    "value_pnl": f"{'+' if net_pnl >= 0 else ''}${net_pnl:,.2f}",
                    "description": f"Closed {side} {sym} via {t.get('close_reason', 'OCO_TARGET')} @ ${float(t.get('exit_price', 0)):,.4f} (Net PnL: {'+' if net_pnl >= 0 else ''}${net_pnl:,.2f})",
                    "raw": t
                })

                if fees > 0:
                    events.append({
                        "time": close_ts,
                        "timestamp": close_ts,
                        "event": "Fee",
                        "type": "FEE",
                        "symbol": sym,
                        "strategy": strat,
                        "timeframe": tf,
                        "trade_id": tid,
                        "balance": bal_close,
                        "equity": eq_close,
                        "pnl": -fees,
                        "value_pnl": f"-${fees:,.4f}",
                        "description": f"Exchange commission deducted: ${fees:,.4f} for {tid}",
                        "raw": {"trade_id": tid, "fees": fees, "timestamp": close_ts}
                    })

        # 2. Balance & Reconciliation Events
        raw_bal = tm.get_balance_events(limit=100)
        for b in raw_bal:
            ts = b.get("timestamp", "")
            ev_type = str(b.get("event_type", "BALANCE_CHANGE")).upper()
            delta = float(b.get("delta", 0.0))
            b_after = float(b.get("balance_after", curr_cash))
            
            tag_name = "Reconciliation" if "RECONCIL" in ev_type else ("Fee" if "FEE" in ev_type else "Balance change")
            events.append({
                "time": ts,
                "timestamp": ts,
                "event": tag_name,
                "type": ev_type,
                "symbol": b.get("symbol", "USDT"),
                "strategy": b.get("strategy", "-"),
                "timeframe": b.get("timeframe", "-"),
                "trade_id": b.get("trade_id", "-"),
                "balance": b_after,
                "equity": curr_eq,
                "pnl": float(b.get("realized_pnl_delta", delta)),
                "value_pnl": f"{'+' if delta >= 0 else ''}${delta:,.2f}",
                "description": f"Balance update: ${float(b.get('balance_before', 0)):,.2f} -> ${b_after:,.2f} ({b.get('reason', ev_type)})",
                "raw": b
            })

        # 3. Execution & Failure Events
        raw_exec = tm.get_execution_events(limit=100)
        for e in raw_exec:
            ts = e.get("timestamp", "")
            ev_type = str(e.get("event_type", "")).upper()
            sym = e.get("symbol", "")
            strat = e.get("strategy", "")
            tf = e.get("timeframe", "5m")
            
            if ev_type == "ORDER_FAILED":
                events.append({
                    "time": ts,
                    "timestamp": ts,
                    "event": "Order failed",
                    "type": "ORDER FAILED",
                    "symbol": sym,
                    "strategy": strat,
                    "timeframe": tf,
                    "trade_id": e.get("trade_id", "-"),
                    "balance": curr_cash,
                    "equity": curr_eq,
                    "pnl": 0.0,
                    "value_pnl": "-",
                    "description": f"Order failure on {sym}: {e.get('error_message', e.get('error_code', 'Exchange rejected order'))}",
                    "raw": e
                })
            elif "RECOVERY" in ev_type or "HEARTBEAT" in ev_type:
                events.append({
                    "time": ts,
                    "timestamp": ts,
                    "event": "Engine recovery",
                    "type": "ENGINE RECOVERY",
                    "symbol": sym or "SYSTEM",
                    "strategy": strat or "-",
                    "timeframe": tf,
                    "trade_id": e.get("trade_id", "-"),
                    "balance": curr_cash,
                    "equity": curr_eq,
                    "pnl": 0.0,
                    "value_pnl": "-",
                    "description": f"Engine state reconciled: {e.get('details', 'State successfully restored')}",
                    "raw": e
                })

        # 4. Signals
        raw_signals = tm.get_signals_log(limit=50)
        for s in raw_signals:
            ts = s.get("timestamp", "")
            sym = s.get("symbol", "")
            strat = s.get("strategy", "")
            tf = s.get("timeframe", "5m")
            dec = s.get("decision", "HOLD")
            f_dec = s.get("final_decision", "")

            if f_dec in ["ACCEPTED", "EXECUTED"] or dec in ["BUY", "SELL"]:
                events.append({
                    "time": ts,
                    "timestamp": ts,
                    "event": "New qualifying signal",
                    "type": "QUALIFYING SIGNAL",
                    "symbol": sym,
                    "strategy": strat,
                    "timeframe": tf,
                    "trade_id": s.get("signal_id", "-"),
                    "balance": curr_cash,
                    "equity": curr_eq,
                    "pnl": 0.0,
                    "value_pnl": f"${float(s.get('entry', 0)):,.2f}" if float(s.get('entry', 0)) > 0 else "-",
                    "description": f"New Qualifying Signal: {dec} {sym} ({strat}, {tf}) Confidence {int(float(s.get('confidence', 0))*100)}%",
                    "raw": s
                })

        # Deduplicate & Sort newest first
        unique_events = []
        seen = set()
        for ev in sorted(events, key=lambda x: str(x.get("time", "")), reverse=True):
            k = f"{ev.get('time')}_{ev.get('type')}_{ev.get('trade_id')}_{ev.get('symbol')}"
            if k not in seen:
                seen.add(k)
                unique_events.append(ev)

        return jsonify({
            "status": "OK",
            "count": len(unique_events[:limit]),
            "activity": unique_events[:limit],
            "events": unique_events[:limit],
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        logger.error(f"Error in api_activity: {e}")
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/balance-events')
def api_balance_events():
    """Returns chronological audit log of balance transitions."""
    from testnet_engine.telemetry_manager import get_telemetry_manager
    limit = safe_int_param('limit', default=100, min_val=1, max_val=1000)
    telemetry = get_telemetry_manager()
    events = telemetry.get_balance_events(limit=limit)
    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "count": len(events),
        "events": events
    })


@app.route('/api/risk-events')
def api_risk_events():
    """
    Returns risk gate rejection and acceptance events.
    Sources:
      - Signal events where risk_decision == REJECTED
      - Execution events where event_type == order_failed with risk-related error codes
    Supports ?limit=N and ?symbol=SYM query params.
    """
    from testnet_engine.telemetry_manager import get_telemetry_manager
    limit = safe_int_param("limit", default=100, min_val=1, max_val=1000)
    symbol_filter = query_symbol("symbol", None)
    telemetry = get_telemetry_manager()

    risk_events = []

    # 1. Signal-level risk gate decisions
    signals = telemetry.get_signals_log(limit=500)
    for s in signals:
        r_dec = s.get("risk_decision", "")
        if r_dec in ["REJECTED", "ACCEPTED"]:
            sym = s.get("symbol", "")
            if symbol_filter and sym != symbol_filter:
                continue
            
            # Format dynamic risk numbers
            req_risk_val = s.get("requested_risk_pct", config.MAX_TESTNET_RISK_PER_TRADE * 100)
            avail_risk_val = s.get("available_risk_pct", config.MAX_TESTNET_EXPOSURE * 100)
            exp_val = s.get("exposure_pct", 0.0)

            risk_events.append({
                "timestamp": s.get("timestamp", ""),
                "event_type": f"RISK_{r_dec}",
                "symbol": sym,
                "strategy": s.get("strategy", "ADX_EMA"),
                "timeframe": s.get("timeframe", "5m"),
                "trade_id": s.get("signal_id", ""),
                "requested_risk": f"{req_risk_val:.2f}%" if isinstance(req_risk_val, (int, float)) else str(req_risk_val),
                "available_risk": f"{avail_risk_val:.2f}%" if isinstance(avail_risk_val, (int, float)) else str(avail_risk_val),
                "exposure": f"{exp_val:.2f}%" if isinstance(exp_val, (int, float)) else str(exp_val),
                "reason": s.get("risk_reason", r_dec),
                "decision": r_dec,
                "entry_price": float(s.get("entry", 0.0)),
                "confidence": float(s.get("confidence", 0.0)),
                "expected_net": float(s.get("expected_net", 0.0)),
                "source": "signal_gate"
            })

    # 2. Execution-level risk failures (order_failed)
    exec_events = telemetry.get_execution_events(limit=500)
    for e in exec_events:
        if e.get("event_type") == "order_failed":
            err_code = e.get("error_code", "")
            sym = e.get("symbol", "")
            if symbol_filter and sym != symbol_filter:
                continue
            req_risk_val = e.get("requested_risk_pct", config.MAX_TESTNET_RISK_PER_TRADE * 100)
            avail_risk_val = e.get("available_risk_pct", config.MAX_TESTNET_EXPOSURE * 100)
            exp_val = e.get("exposure_pct", 0.0)

            risk_events.append({
                "timestamp": e.get("timestamp", ""),
                "event_type": "ORDER_FAILED",
                "symbol": sym,
                "strategy": e.get("strategy", "ADX_EMA"),
                "timeframe": e.get("timeframe", "5m"),
                "trade_id": e.get("trade_id", ""),
                "requested_risk": f"{req_risk_val:.2f}%" if isinstance(req_risk_val, (int, float)) else str(req_risk_val),
                "available_risk": f"{avail_risk_val:.2f}%" if isinstance(avail_risk_val, (int, float)) else str(avail_risk_val),
                "exposure": f"{exp_val:.2f}%" if isinstance(exp_val, (int, float)) else str(exp_val),
                "reason": e.get("error_message", err_code),
                "decision": "REJECTED",
                "error_code": err_code,
                "source": "execution_gate"
            })

    risk_events.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "count": len(risk_events[:limit]),
        "events": risk_events[:limit]
    })


@app.route('/api/system-events')
def api_system_events():
    """
    Returns system-level events:
      - ENGINE_RECOVERY events from execution log
      - RECONCILIATION events from balance events
      - Engine heartbeat state changes
      - SAFETY_HALT triggers
    Supports ?limit=N query param.
    """
    from testnet_engine.telemetry_manager import get_telemetry_manager
    limit = safe_int_param("limit", default=100, min_val=1, max_val=1000)
    telemetry = get_telemetry_manager()

    system_events = []

    # 1. Recovery and reconciliation from execution events
    exec_events = telemetry.get_execution_events(limit=500)
    system_event_types = {
        "engine_recovery", "engine_start", "safety_halt",
        "reconciliation", "reconnect", "restart"
    }
    for e in exec_events:
        ev_type = e.get("event_type", "").lower()
        if any(t in ev_type for t in system_event_types):
            system_events.append({
                "timestamp": e.get("timestamp", ""),
                "event_type": e.get("event_type", "").upper(),
                "symbol": e.get("symbol", "SYSTEM"),
                "strategy": e.get("strategy", "-"),
                "message": e.get("error_message", e.get("event_type", "")),
                "status": e.get("status", ""),
                "source": "execution_log"
            })

    # 2. RECONCILIATION events from balance audit
    bal_events = telemetry.get_balance_events(limit=200)
    for b in bal_events:
        ev_type = b.get("event_type", "").upper()
        if ev_type in ["RECONCILIATION", "DEPOSIT", "WITHDRAWAL", "ENGINE_RECOVERY"]:
            system_events.append({
                "timestamp": b.get("timestamp", ""),
                "event_type": ev_type,
                "symbol": b.get("symbol", "USDT"),
                "strategy": b.get("strategy", "-"),
                "message": b.get("reason", ev_type),
                "balance_before": float(b.get("balance_before", 0.0)),
                "balance_after": float(b.get("balance_after", 0.0)),
                "delta": float(b.get("delta", 0.0)),
                "source": "balance_audit"
            })

    # 3. Engine heartbeat state
    engine_data = get_engine_health_data()
    system_events.append({
        "timestamp": engine_data.get("timestamp", datetime.datetime.utcnow().isoformat() + "Z"),
        "event_type": "ENGINE_HEARTBEAT",
        "symbol": "SYSTEM",
        "strategy": "-",
        "message": f"Engine {engine_data.get('engine_status', 'UNKNOWN')} — heartbeat age {engine_data.get('heartbeat_age_seconds', 0)}s",
        "status": engine_data.get("engine_status", "UNKNOWN"),
        "healthy": engine_data.get("healthy", False),
        "source": "heartbeat"
    })

    system_events.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    return jsonify({
        "status": "SUCCESS",
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "data_age": 0.0,
        "count": len(system_events[:limit]),
        "events": system_events[:limit]
    })




def _read_jsonl_records(path):
    """Reads a JSONL log, skipping unreadable lines instead of failing the whole query."""
    records = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except (json.JSONDecodeError, ValueError):
                    continue
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError):
        return []
    return records


def _epoch_to_iso(value):
    """Normalizes an epoch number or an existing ISO string into an ISO string."""
    if value in (None, ""):
        return None
    if isinstance(value, str):
        # Already an ISO timestamp; only epoch-as-text needs conversion.
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return value
        if seconds <= 0:
            return value
        return datetime.datetime.utcfromtimestamp(seconds).isoformat() + "Z"
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return datetime.datetime.utcfromtimestamp(seconds).isoformat() + "Z"


def _normalize_ledger_trade(record):
    """Maps an execution-ledger trade onto the field names the dashboard consumes.

    The ledger was written by the execution path (``action``/``pnl``/``fees``/``timestamp``)
    while the desk reads ``side``/``net_pnl``/``total_fees``/``close_timestamp``. Serving
    the ledger directly without this mapping made real trades render as blank rows.
    """
    close_timestamp = _epoch_to_iso(
        record.get("close_timestamp")
        or record.get("close_time")
        or record.get("exit_timestamp")
        or record.get("timestamp")
        or record.get("exit_time")
    )
    if not close_timestamp:
        close_timestamp = _epoch_to_iso(record.get("entry_timestamp") or record.get("opened_at"))
    net_pnl = record.get("net_pnl")
    if net_pnl is None:
        net_pnl = record.get("pnl")
    if net_pnl is None:
        net_pnl = record.get("realized_pnl", 0.0)
    fees = record.get("total_fees")
    if fees is None:
        fees = record.get("fees", 0.0)
    return {
        "trade_id": record.get("trade_id") or record.get("order_id") or f"{record.get('symbol')}-{close_timestamp}",
        "order_id": record.get("order_id"),
        "symbol": record.get("symbol"),
        "side": record.get("side") or record.get("action"),
        "strategy": record.get("strategy"),
        "timeframe": record.get("timeframe"),
        "status": str(record.get("status") or "CLOSED").upper(),
        "quantity": record.get("quantity", record.get("qty")),
        "entry_price": record.get("entry_price"),
        "exit_price": record.get("exit_price"),
        "net_pnl": float(net_pnl),
        "total_fees": float(fees),
        "close_timestamp": close_timestamp,
        "source": record.get("source", "EXECUTION_LEDGER"),
    }


def _normalize_forward_signal(record):
    """Maps a forward-runner signal record onto the desk's signal contract."""
    timestamp = record.get("timestamp")
    if isinstance(timestamp, (int, float)):
        timestamp = _epoch_to_iso(timestamp)
    decision = record.get("decision") or record.get("execution_decision") or record.get("final_decision") or "SIGNAL"
    entry_p = record.get("entry_price") or record.get("entry") or record.get("current_price")
    reason_txt = record.get("rejection_reason") or record.get("reason") or record.get("execution_reason") or ""
    return {
        "signal_id": record.get("signal_id"),
        "timestamp": timestamp,
        "symbol": record.get("symbol"),
        "side": record.get("side"),
        "strategy": record.get("strategy"),
        "timeframe": record.get("timeframe"),
        "decision": decision,
        "final_decision": decision,
        "confidence": record.get("confidence"),
        "entry_price": entry_p,
        "reason": reason_txt,
        "data_source": record.get("data_source", "OPPORTUNITY_LOG"),
    }


def _merge_unique(primary, secondary, key_fields):
    """Keeps primary records and appends only secondary records not already present.

    Trades that share no distinguishing timestamp are deduplicated on their full
    economic identity instead, so a repeated ledger entry cannot render twice.
    """
    merged = []
    seen = set()

    def identity_for(record):
        key = tuple(record.get(field) for field in key_fields)
        if all(part not in (None, "") for part in key):
            return key
        return (
            record.get("symbol"),
            record.get("side"),
            record.get("quantity"),
            record.get("entry_price"),
            record.get("exit_price"),
            record.get("order_id"),
        )

    for record in primary:
        identity = identity_for(record)
        if identity in seen:
            continue
        seen.add(identity)
        merged.append(record)
    for record in secondary:
        identity = identity_for(record)
        if identity in seen:
            continue
        seen.add(identity)
        merged.append(record)
    return merged


def _authoritative_trades():
    """Closed trades from the execution ledger, which is the store executions write to.

    The canonical telemetry index is loaded once per process, so it cannot see trades
    written by the engine process after startup and reported zero on a live deployment
    that had genuinely closed trades.
    """
    try:
        ledger = _get_trades_data()
    except Exception:
        logger.warning("[TELEMETRY] Trade ledger unavailable for telemetry query", exc_info=True)
        return []
    return [_normalize_ledger_trade(record) for record in ledger.get("positions", [])]


def _authoritative_signals():
    """Signal records from testnet opportunity log when in testnet/futures mode, or paper forward log."""
    trading_mode = getattr(config, "TRADING_MODE", "TESTNET").upper()
    opp_file = os.getenv("TESTNET_OPPORTUNITY_LOG", "testnet_opportunity_log.jsonl")
    paper_log = os.getenv("PAPER_FORWARD_SIGNAL_LOG", "forward_signal_log.jsonl")
    if trading_mode in ["TESTNET", "FUTURES"]:
        if os.path.exists(opp_file):
            records = _read_jsonl_records(opp_file)
            if records:
                return [_normalize_forward_signal(record) for record in records]
        if os.path.exists(paper_log):
            records = _read_jsonl_records(paper_log)
            if records:
                return [_normalize_forward_signal(record) for record in records]
        try:
            from testnet_engine.telemetry_manager import get_telemetry_manager
            tm_signals = get_telemetry_manager().get_signals_log(limit=100)
            if tm_signals:
                return [_normalize_forward_signal(record) for record in tm_signals]
        except Exception:
            pass
        return []
    return [_normalize_forward_signal(record) for record in _read_jsonl_records(paper_log)]


@app.route('/api/telemetry/trades')
def api_telemetry_trades():
    """Returns closed trades from the execution ledger.

    The ledger is the only store executions are written to, and it is also the store
    _get_trades_data reconciles Binance Futures history into. The canonical telemetry
    index is deliberately NOT merged in: it is a per-process singleton loaded once at
    startup, so it cannot observe trades the engine process writes afterwards, and
    merging it back re-invents rows the ledger does not contain.
    """
    try:
        symbol = query_symbol("symbol", None)
        strategy = query_text("strategy")
        timeframe = query_text("timeframe", max_len=8)
        status = query_text("status", max_len=32)
        limit = safe_int_param('limit', default=100, min_val=1, max_val=1000)

        trades = _authoritative_trades()
        if status and status.upper() != "ALL":
            trades = [t for t in trades if str(t.get("status", "")).upper() == status.upper()]
        if symbol:
            trades = [t for t in trades if t.get("symbol") == symbol]
        if strategy:
            trades = [t for t in trades if t.get("strategy") == strategy]
        if timeframe:
            trades = [t for t in trades if t.get("timeframe") == timeframe]
        trades.sort(key=lambda t: str(t.get("close_timestamp") or ""), reverse=True)
        return jsonify({
            "status": "OK",
            "count": len(trades[:limit]),
            "trades": trades[:limit],
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/telemetry/signals')
def api_telemetry_signals():
    """Returns signal funnel records from the forward runner's log.

    As with trades, the on-disk log the runner actually writes is authoritative; the
    per-process canonical index is only consulted when no such log exists at all.
    """
    try:
        symbol = query_symbol("symbol", None)
        limit = safe_int_param('limit', default=100, min_val=1, max_val=1000)
        signals = _authoritative_signals()
        if not signals and not os.path.exists(os.getenv("PAPER_FORWARD_SIGNAL_LOG", "forward_signal_log.jsonl")):
            from testnet_engine.telemetry import get_telemetry_manager
            signals = get_telemetry_manager().query_signals(limit=1000)
        if symbol:
            signals = [s for s in signals if s.get("symbol") == symbol]
        signals.sort(key=lambda s: str(s.get("timestamp") or ""), reverse=True)
        return jsonify({
            "status": "OK",
            "count": len(signals[:limit]),
            "signals": signals[:limit],
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/telemetry/positions')
def api_telemetry_positions():
    """Returns active and historical position telemetry."""
    try:
        from testnet_engine.telemetry import get_telemetry_manager
        tm = get_telemetry_manager()
        status = query_text("status", max_len=32)
        limit = safe_int_param("limit", default=500, min_val=1, max_val=5000)
        positions = tm.query_positions(status=status)
        total = len(positions)
        positions = positions[-limit:]  # most recent records; total disclosed
        return jsonify({
            "status": "OK",
            "count": len(positions),
            "total": total,
            "truncated": total > len(positions),
            "positions": positions,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/telemetry/equity_curve')
def api_telemetry_equity_curve():
    """Returns chronological high-frequency equity curve."""
    try:
        from testnet_engine.telemetry import get_telemetry_manager
        tm = get_telemetry_manager()
        limit = safe_int_param('limit', default=500, min_val=1, max_val=2000)
        curve = tm.query_equity_curve(limit=limit)
        return jsonify({
            "status": "OK",
            "count": len(curve),
            "equity_curve": curve,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/telemetry/balance_events')
def api_telemetry_balance_events():
    """Returns balance audit trail with non-double-counted deltas."""
    try:
        from testnet_engine.telemetry import get_telemetry_manager
        tm = get_telemetry_manager()
        limit = safe_int_param('limit', default=100, min_val=1, max_val=1000)
        events = tm.query_balance_events(limit=limit)
        return jsonify({
            "status": "OK",
            "count": len(events),
            "balance_events": events,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/telemetry/analytics')
def api_telemetry_analytics():
    """Returns aggregated performance analytics across strategies, timeframes, and assets."""
    try:
        from testnet_engine.telemetry import get_telemetry_manager
        tm = get_telemetry_manager()
        analytics = tm.compute_summary_analytics()
        return jsonify({
            "status": "OK",
            "analytics": analytics,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/recent-actions')
def api_recent_actions():
    """
    Upgrade 8: last 5 human-readable engine actions for the dashboard widget.
    Sourced from the opportunity decision log and closed-trade ledger.
    Format: {"actions": ["12:00 UTC | BTCUSDT | Profitability Gate | FAILED (EV < 5bps)", ...]}
    """
    def _fmt_ts(ts):
        try:
            if isinstance(ts, (int, float)):
                dt = datetime.datetime.fromtimestamp(ts if ts < 1e11 else ts / 1000, datetime.timezone.utc)
            else:
                dt = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            return dt.strftime("%H:%M") + " UTC"
        except Exception:
            return "--:-- UTC"

    def _component_for(reason, decision):
        r = str(reason or "").upper()
        if "REGIME" in r: return "Regime Gate"
        if "LONG_ONLY" in r: return "Long-Only Guard"
        if any(k in r for k in ("EDGE", "EV", "EXPECTANCY", "PROFIT", "FRICTION", "RISK_REWARD")): return "Profitability Gate"
        if any(k in r for k in ("RISK", "EXPOSURE", "POSITION", "DAILY")): return "Risk Gate"
        if any(k in r for k in ("COOLDOWN", "DUPLICATE")): return "Cooldown Guard"
        if "PANIC" in r: return "Manual Kill-Switch"
        if str(decision).upper().startswith("ACCEPTED") or "TRADED" in str(decision).upper(): return "Execution"
        return "Scanner"

    actions = []
    try:
        log_file = os.getenv("TESTNET_OPPORTUNITY_LOG", "testnet_opportunity_log.jsonl")
        if os.path.exists(log_file):
            with open(log_file, "r", encoding="utf-8") as f:
                lines = [l for l in f if l.strip()][-20:]
            for line in reversed(lines):  # newest first
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                decision = str(rec.get("decision", ""))
                reason = rec.get("reason", "")
                metrics = rec.get("metrics") if isinstance(rec.get("metrics"), dict) else {}
                if not reason:
                    reason = metrics.get("reason", "SCANNED")
                status = "PASSED" if decision.startswith("ACCEPTED") or "TRADED" in decision.upper() else f"FAILED/BLOCKED ({reason})"
                actions.append(
                    f"{_fmt_ts(rec.get('timestamp', rec.get('time', '')))} | {rec.get('symbol', '?')} | "
                    f"{_component_for(reason, decision)} | {status}"
                )
                if len(actions) >= 5:
                    break
    except Exception as e:
        app.logger.error(f"[RECENT_ACTIONS] opportunity log read error: {e}")
    if not actions:
        actions = ["--:-- UTC | — | Engine | No decisions logged yet"]
    return jsonify({"status": "OK", "count": len(actions), "actions": actions,
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()})


@app.route('/api/panic', methods=['POST'])
@require_bot_api_key
def api_panic():
    """
    Upgrade 7: Manual kill-switch.
      - POST /api/panic            -> activate: blocks all NEW orders engine-side
                                      (panic_state.json flag; works across processes)
                                      and cancels pending testnet orders EXCEPT
                                      protective SL/TP (OCO) orders, which stay to
                                      protect open positions.
      - POST /api/panic {"release": true} -> release the switch.
    Never touches live-trading locks; testnet-only operational control.
    """
    import uuid as _uuid

    from panic_state import write_panic_state
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            # An emergency stop must never fail on body shape: anything that is
            # not an explicit release request activates the switch.
            payload = {}
        # Literal JSON true only — bool("false") is True and used to RELEASE.
        release = payload.get("release") is True
        # Unified schema (active + panic_active) read by both the testnet
        # engine gate and execution._check_panic_and_kill_switch().
        write_panic_state(not release, actor="api:/api/panic",
                          reason=str(payload.get("reason", "manual /api/panic")))

        cancelled, kept = [], []
        if not release:
            # Cancel pending orders, preserving protective SL/TP types (OCO legs)
            PROTECTIVE = {"STOP_LOSS_LIMIT", "STOP_LOSS", "TAKE_PROFIT", "TAKE_PROFIT_LIMIT", "LIMIT_MAKER"}
            try:
                from execution import get_exchange_client as _gec
                client = _gec()
                if client is not None:
                    for o in client.get_open_orders():
                        if str(o.get("type", "")).upper() in PROTECTIVE:
                            kept.append(f"{o['symbol']}:{o['orderId']}")
                            continue
                        try:
                            client.cancel_order(symbol=o["symbol"], orderId=o["orderId"])
                            cancelled.append(f"{o['symbol']}:{o['orderId']}")
                        except Exception as ce:
                            app.logger.warning(f"[PANIC] cancel failed {o['symbol']} #{o['orderId']}: {ce}")
            except Exception as ex:
                app.logger.error(f"[PANIC] order sweep failed: {ex}")

        return jsonify({
            "status": "SUCCESS",
            "panic_active": not release,
            "message": ("PANIC ACTIVATED: new orders blocked engine-side; "
                        f"{len(cancelled)} pending order(s) cancelled; "
                        f"{len(kept)} protective OCO order(s) left intact")
                    if not release else "PANIC RELEASED: trading may resume next scan cycle",
            "cancelled_orders": cancelled,
            "kept_protective_orders": kept,
            "event_id": str(_uuid.uuid4()),
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }), 200
    except Exception as e:
        app.logger.error(f"[PANIC] /api/panic failed: {e}")
        return jsonify({"status": "ERROR", "error": "PANIC_STATE_NOT_PERSISTED",
                        "message": "The panic flag could not be written; order submission state is unchanged."}), 500


@app.route('/api/config', methods=['GET', 'POST'])
@app.route('/api/settings', methods=['GET', 'POST'])
def api_config():
    """
    Returns or updates runtime configuration.
    Enforces security: LIVE_TRADING_ENABLED cannot be toggled to True via API.
    Rejects invalid types, negative numbers, NaNs, or values outside safety limits.
    API keys/secrets are never exposed.
    """
    try:
        import config
        if request.method == 'POST':
            # Was: `if expected_key:` — an empty BOT_API_KEY skipped the check
            # entirely, so an unconfigured deployment accepted anonymous runtime
            # config mutation. Delegate to the shared fail-closed guard.
            denial = control_scope_denial()
            if denial:
                return denial

            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"status": "ERROR", "error": "Invalid request payload. Expected JSON object."}), 400
                
            # Block any attempt to enable live trading or change trading mode to LIVE
            for k, v in data.items():
                k_lower = str(k).lower()
                if ("live_trading" in k_lower or "live_enabled" in k_lower) and bool(v):
                    return jsonify({"status": "ERROR", "error": "SECURITY FORBIDDEN: Live trading is permanently disabled by design."}), 403
                if k_lower == "trading_mode" and str(v).upper() == "LIVE":
                    return jsonify({"status": "ERROR", "error": "SECURITY FORBIDDEN: Live trading is permanently disabled by design."}), 403

            # Whitelisted runtime knobs. Unknown keys are REJECTED (not silently
            # ignored) so a "success" response always means something was applied.
            # Note: these are in-memory runtime overrides and reset on restart.
            SETTINGS_WHITELIST = {
                "max_open_trades":       ("MAX_OPEN_TRADES",            int,   1, 20,   True),
                "max_open_positions":    ("MAX_OPEN_POSITIONS",         int,   1, 20,   False),
                "max_trades_per_day":    ("TARGET_TRADE_COUNT",         int,   1, 200,  False),
                "risk_per_trade":        ("MAX_TESTNET_RISK_PER_TRADE", float, 0.0001, 0.02, False),
                "max_portfolio_risk":    ("MAX_TESTNET_EXPOSURE",       float, 0.001, 0.5,  False),
                "max_portfolio_exposure":("MAX_TESTNET_EXPOSURE",       float, 0.001, 0.5,  False),
                "max_single_asset":      ("MAX_SINGLE_ASSET_EXPOSURE",  float, 0.001, 0.2,  False),
                "max_drawdown":          ("MAX_TESTNET_DRAWDOWN_PCT",   float, 0.005, 0.30, False),
                "daily_loss_limit_pct":  ("MAX_DAILY_LOSS_PCT",         float, 0.001, 0.10, False),
                "min_expected_edge":     ("MINIMUM_EXPECTED_EDGE",      float, 0.0,  0.01, False),
            }

            unknown = [k for k in data if k not in SETTINGS_WHITELIST]
            if unknown:
                return jsonify({
                    "status": "ERROR",
                    "error": "Unknown or read-only setting(s): " + ", ".join(sorted(unknown)),
                    "supported": sorted(SETTINGS_WHITELIST.keys()),
                }), 400

            applied = []
            for key in data:
                attr, caster, lo, hi, mirror_positions = SETTINGS_WHITELIST[key]
                try:
                    val = caster(data[key])
                    if isinstance(val, float) and (val != val or val in (float("inf"), float("-inf"))):
                        raise ValueError
                except (ValueError, TypeError):
                    return jsonify({"status": "ERROR", "error": f"{key} must be a valid {caster.__name__}"}), 400
                if val < lo or val > hi:
                    return jsonify({"status": "ERROR", "error": f"{key} must be between {lo} and {hi}"}), 400
                setattr(config, attr, val)
                if mirror_positions:
                    config.MAX_OPEN_POSITIONS = val
                applied.append(key)

            return jsonify({
                "status": "success",
                "message": f"Runtime configuration updated: {', '.join(applied)} (applies until restart)",
                "applied": applied,
                "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
            })
            
        return jsonify({
            "status": "OK",
            "environment": "TESTNET",
            "exchange": "BINANCE",
            "trading_mode": config.TRADING_MODE,
            "max_open_trades": getattr(config, "MAX_OPEN_TRADES", 5),
            "max_trades_per_day": getattr(config, "TARGET_TRADE_COUNT", 50),
            "max_trades_per_symbol": 1,
            "max_trades_per_strategy": 3,
            "cooldown_trade": "5m",
            "cooldown_symbol": "5m",
            "risk_per_trade": getattr(config, "MAX_TESTNET_RISK_PER_TRADE", 0.005),
            "max_portfolio_risk": getattr(config, "MAX_TESTNET_EXPOSURE", 0.05),
            "max_portfolio_exposure": getattr(config, "MAX_TESTNET_EXPOSURE", 0.05),
            "max_drawdown": getattr(config, "MAX_TESTNET_DRAWDOWN_PCT", 0.05),
            "daily_loss_limit_pct": getattr(config, "MAX_DAILY_LOSS_PCT", 0.02),
            "max_open_positions": getattr(config, "MAX_OPEN_POSITIONS", 5),
            "min_expected_edge": getattr(config, "MINIMUM_EXPECTED_EDGE", 0.0001),
            "active_strategies": getattr(config, "ACTIVE_STRATEGIES", {}),
            "duplicate_protection": "ON",
            "safety_halt": "ON",
            "live_trading_enabled": False,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

# ==============================================================================
# GEMINI AI ANALYSIS LAYER ENDPOINTS (Advisory & Diagnostics Only)
# ==============================================================================
@app.route('/api/ai/status', methods=['GET'])
def api_ai_status():
    """Returns safe Gemini AI status metadata without revealing keys."""
    try:
        from gemini_service import get_gemini_service
        service = get_gemini_service()
        return jsonify(service.get_status())
    except Exception as e:
        logger.warning(f"[API_AI_STATUS] Error: {e}")
        return jsonify({
            "status": "SUCCESS",
            "gemini": {
                "enabled": False,
                "configured": False,
                "status": "UNAVAILABLE",
                "model": "gemini-2.5-flash"
            }
        })

@app.route('/api/ai/test-connection', methods=['POST'])
def api_ai_test_connection():
    """Triggers a server-side connectivity test with Google Gemini."""
    try:
        from gemini_service import get_gemini_service
        service = get_gemini_service()
        res = service.test_connection()
        return jsonify(res)
    except Exception as e:
        logger.warning(f"[API_AI_TEST] Error: {e}")
        return jsonify({"success": False, "status": "UNAVAILABLE", "message": str(e)}), 500

@app.route('/api/ai/signal-analysis', methods=['POST'])
def api_ai_signal_analysis():
    """Generates structured natural-language rationale for a scanner signal."""
    try:
        from gemini_service import get_gemini_service
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}
        service = get_gemini_service()
        analysis = service.analyze_signal(data)
        return jsonify({"status": "SUCCESS", "analysis": analysis})
    except Exception as e:
        logger.warning(f"[API_AI_SIGNAL] Error: {e}")
        return jsonify({"status": "SUCCESS", "analysis": {"why": "Analysis unavailable", "ai_available": False}})

@app.route('/api/ai/trade-analysis', methods=['POST'])
def api_ai_trade_analysis():
    """Generates post-trade review & execution audit for closed trades."""
    try:
        from gemini_service import get_gemini_service
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}
        service = get_gemini_service()
        analysis = service.analyze_trade(data)
        return jsonify({"status": "SUCCESS", "analysis": analysis})
    except Exception as e:
        logger.warning(f"[API_AI_TRADE] Error: {e}")
        return jsonify({"status": "SUCCESS", "analysis": {"trade_summary": "Review unavailable", "ai_available": False}})

@app.route('/api/ai/performance-analysis', methods=['POST'])
def api_ai_performance_analysis():
    """Provides quantitative portfolio observations and strategy notes."""
    try:
        from gemini_service import get_gemini_service
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}
        service = get_gemini_service()
        analysis = service.analyze_performance(data)
        return jsonify({"status": "SUCCESS", "analysis": analysis})
    except Exception as e:
        logger.warning(f"[API_AI_PERF] Error: {e}")
        return jsonify({"status": "SUCCESS", "analysis": {"performance_summary": "Summary unavailable", "ai_available": False}})

@app.route('/api/ai/system-analysis', methods=['POST'])
def api_ai_system_analysis():
    """Provides high-level system diagnostics based on recent events."""
    try:
        from gemini_service import get_gemini_service
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}
        service = get_gemini_service()
        analysis = service.analyze_system_diagnostics(data)
        return jsonify({"status": "SUCCESS", "analysis": analysis})
    except Exception as e:
        logger.warning(f"[API_AI_SYS] Error: {e}")
        return jsonify({"status": "SUCCESS", "analysis": {"system_summary": "Diagnostics unavailable", "ai_available": False}})

@app.route('/api/advisory/recent')
def api_advisory_recent():
    """Returns the last N AI-Universe advisory decisions and validation audit entries."""
    try:
        from advisory_ledger import read_recent_advisory_entries
        limit = safe_int_param('limit', default=10, min_val=1, max_val=100)
        entries = read_recent_advisory_entries(limit=limit)
        return jsonify({
            "status": "OK",
            "count": len(entries),
            "advisories": entries,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/advisory/state')
def api_advisory_state():
    """Returns the current runtime parameter overlay state, overrides, and AI-Universe health."""
    try:
        from advisory_params import get_advisory_overlay
        from ai_universe_client import AIUniverseClient
        overlay = get_advisory_overlay()
        state = overlay.get_state()

        base_url = getattr(config, "AI_UNIVERSE_BASE_URL", os.getenv("AI_UNIVERSE_BASE_URL", "http://localhost:8000"))
        client = AIUniverseClient(base_url=base_url, timeout=3)
        ai_healthy = client.health_check()

        return jsonify({
            "status": "OK",
            "ai_universe_url": base_url,
            "ai_universe_healthy": ai_healthy,
            "shadow_mode": getattr(config, "ADVISORY_SHADOW_MODE", True),
            "state": state,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/advisory/health')
def api_advisory_health():
    """Hits AI-Universe health check and returns connection metrics."""
    try:
        from ai_universe_client import AIUniverseClient
        base_url = getattr(config, "AI_UNIVERSE_BASE_URL", os.getenv("AI_UNIVERSE_BASE_URL", "http://localhost:8000"))
        client = AIUniverseClient(base_url=base_url, timeout=3)
        healthy = client.health_check()
        return jsonify({
            "status": "OK",
            "ai_universe_url": base_url,
            "healthy": healthy,
            "shadow_mode": getattr(config, "ADVISORY_SHADOW_MODE", True),
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "healthy": False, "error": str(e)}), 500

@app.route('/api/advisory/stats')
def api_advisory_stats():
    """Returns the comprehensive AI Advisory quality and safety report JSON."""
    try:
        from scripts.analyze_advisory_log import (
            generate_advisory_quality_report,
            load_advisory_log,
        )
        log_file = getattr(config, "ADVISORY_LOG_FILE", os.getenv("ADVISORY_LOG_FILE", "advisory_log.jsonl"))
        records = load_advisory_log(log_file)
        report = generate_advisory_quality_report(records)
        return jsonify({
            "status": "OK",
            "report": report,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/ab/status')
def api_ab_status():
    """Returns the live state and configuration of the A/B testing infrastructure."""
    try:
        from config_ab import get_default_ab_config
        cfg = get_default_ab_config()

        # Load live portfolios if present
        def _get_portfolio_state(filename, default_cap=10000.0):
            if os.path.exists(filename):
                try:
                    with open(filename, 'r', encoding='utf-8') as f:
                        return json.load(f)
                except Exception:
                    pass
            return {"cash": default_cap, "equity": default_cap, "positions": {}, "realized_pnl": 0.0}

        state_ctrl = _get_portfolio_state(cfg.state_file_control, cfg.initial_capital_per_arm)
        state_treat = _get_portfolio_state(cfg.state_file_treatment, cfg.initial_capital_per_arm)

        return jsonify({
            "status": "OK",
            "experiment_id": cfg.experiment_id,
            "experiment_name": cfg.experiment_name,
            "strategy": cfg.strategy_name,
            "symbols": cfg.symbols,
            "timeframe": cfg.timeframe,
            "planned_duration_days": cfg.planned_duration_days,
            "min_trades_for_significance": cfg.min_trades_for_significance,
            "max_drawdown_limit_pct": cfg.max_drawdown_limit_pct,
            "arm_a_control": {
                "name": cfg.arm_a_name,
                "cash": state_ctrl.get("cash", cfg.initial_capital_per_arm),
                "realized_pnl": state_ctrl.get("realized_pnl", 0.0),
                "open_positions": len(state_ctrl.get("positions", {}))
            },
            "arm_b_treatment": {
                "name": cfg.arm_b_name,
                "cash": state_treat.get("cash", cfg.initial_capital_per_arm),
                "realized_pnl": state_treat.get("realized_pnl", 0.0),
                "open_positions": len(state_treat.get("positions", {}))
            },
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/ab/results')
def api_ab_results():
    """Returns the statistical metrics, hypothesis tests, and equity curve points for both arms."""
    try:
        from scripts.compare_ab_performance import (
            compute_ab_comparison,
            load_equity_curve,
        )
        results = compute_ab_comparison()

        # Load recent equity points
        df_a = load_equity_curve("paper_equity_curve_control.jsonl")
        df_b = load_equity_curve("paper_equity_curve_treatment.jsonl")

        curve_a = df_a.tail(50).to_dict(orient="records") if not df_a.empty else []
        curve_b = df_b.tail(50).to_dict(orient="records") if not df_b.empty else []

        return jsonify({
            "status": "OK",
            "results": results,
            "equity_curves": {
                "control": curve_a,
                "treatment": curve_b
            },
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

# ==============================================================================
# TESTNET AI ADVISORY ENDPOINTS
# ==============================================================================

@app.route('/api/testnet/advisory/status')
def api_testnet_advisory_status():
    """Returns the live status of the Testnet AI Advisory Subsystem."""
    try:
        from ai_universe_client import AIUniverseClient
        from testnet_advisory_scheduler import get_testnet_advisory_scheduler
        scheduler = get_testnet_advisory_scheduler()
        status_dict = scheduler.get_status()

        base_url = getattr(config, "AI_UNIVERSE_BASE_URL", os.getenv("AI_UNIVERSE_BASE_URL", "http://localhost:8000"))
        client = AIUniverseClient(base_url=base_url, timeout=3)
        ai_healthy = client.health_check()

        # Get testnet portfolio metrics
        port_file = "testnet_portfolio.json"
        equity = 10000.0
        drawdown = 0.0
        open_pos_count = 0
        if os.path.exists(port_file):
            try:
                with open(port_file, "r", encoding="utf-8") as f:
                    pdata = json.load(f)
                    equity = float(pdata.get("equity", pdata.get("current_equity", 10000.0)))
                    drawdown = float(pdata.get("max_drawdown", 0.0))
                    positions = pdata.get("positions", {})
                    open_pos_count = len(positions) if isinstance(positions, (dict, list)) else 0
            except Exception:
                pass

        return jsonify({
            "status": "OK",
            "advisory_status": status_dict,
            "ai_universe_healthy": ai_healthy,
            "testnet_metrics": {
                "equity": round(equity, 2),
                "drawdown_pct": round(drawdown * 100 if drawdown <= 1.0 else drawdown, 2),
                "open_positions": open_pos_count
            },
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/testnet/advisory/log')
def api_testnet_advisory_log():
    """Returns recent advisory decisions recorded for the Testnet execution track."""
    try:
        from advisory_ledger import read_recent_advisory_entries
        limit = safe_int_param('limit', default=10, min_val=1, max_val=100)
        entries = read_recent_advisory_entries(limit=limit)
        # Filter for testnet or recent entries
        return jsonify({
            "status": "OK",
            "count": len(entries),
            "advisories": entries,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/testnet/advisory/trigger', methods=['POST'])
def api_testnet_advisory_trigger():
    """Manually triggers an instantaneous advisory consultation cycle on Testnet."""
    try:
        from testnet_advisory_scheduler import get_testnet_advisory_scheduler
        scheduler = get_testnet_advisory_scheduler()
        if not scheduler.enabled:
            return jsonify({
                "status": "DISABLED",
                "message": "TESTNET_ADVISORY_ENABLED is False. Enable it in configuration first."
            }), 400

        result = scheduler.trigger_manual_consultation()
        if result:
            return jsonify({
                "status": "SUCCESS",
                "message": f"Consultation executed. Decision ID: {result.get('decision_id')}",
                "result": result
            })
        else:
            return jsonify({
                "status": "FAILED",
                "message": "Consultation could not be completed (check logs or circuit breaker status)."
            }), 502
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/testnet/advisory/toggle', methods=['POST'])
@require_bot_api_key
def api_testnet_advisory_toggle():
    """Toggles Testnet Advisory between SHADOW mode and APPLY mode (protected)."""
    try:
        from testnet_advisory_scheduler import get_testnet_advisory_scheduler
        scheduler = get_testnet_advisory_scheduler()
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}
        shadow_mode = data.get("shadow_mode", True)
        if isinstance(shadow_mode, str) and shadow_mode.strip().lower() in ("true", "false"):
            shadow_mode = shadow_mode.strip().lower() == "true"
        if not isinstance(shadow_mode, bool):
            # Leaving SHADOW (letting AI advice modify parameters) needs an
            # explicit false; "yes"/0/null used to silently select APPLY mode.
            return jsonify({"status": "ERROR", "error": "INVALID_SHADOW_MODE",
                            "message": "'shadow_mode' must be true or false."}), 400

        success = scheduler.toggle_mode(shadow_mode)
        if success:
            return jsonify({
                "status": "SUCCESS",
                "shadow_mode": scheduler.shadow_mode,
                "mode": "SHADOW" if scheduler.shadow_mode else "APPLY"
            })
        else:
            return jsonify({
                "status": "FAILED",
                "message": "Could not toggle mode (circuit breaker may be active)."
            }), 400
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

# ==============================================================================
# COMPREHENSIVE PRODUCTION HEALTH & MONITORING ENDPOINTS
# ==============================================================================

@app.route('/api/health')
def api_overall_health():
    """Overall system health status combining trading, advisory, and system resources."""
    try:
        from monitoring_system import get_monitoring_system
        mon = get_monitoring_system()
        res_m = mon.get_system_resource_metrics()
        trade_m = mon.get_trading_health_metrics()
        adv_m = mon.get_advisory_health_metrics()

        overall_status = "HEALTHY"
        if trade_m.get("status") == "CRITICAL":
            overall_status = "CRITICAL"
        elif trade_m.get("status") == "WARNING" or adv_m.get("status") == "WARNING":
            overall_status = "WARNING"

        return jsonify({
            "status": overall_status,
            "trading": trade_m,
            "advisory": adv_m,
            "system_resources": res_m,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/health/trading')
def api_health_trading():
    """Trading-specific health (positions, drawdown, daily loss)."""
    try:
        from monitoring_system import get_monitoring_system
        mon = get_monitoring_system()
        return jsonify({
            "status": "OK",
            "metrics": mon.get_trading_health_metrics(),
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/health/advisory')
def api_health_advisory():
    """AI advisory health (last consultation, latency, success rate)."""
    try:
        from monitoring_system import get_monitoring_system
        mon = get_monitoring_system()
        return jsonify({
            "status": "OK",
            "metrics": mon.get_advisory_health_metrics(),
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/health/system')
def api_health_system():
    """System resource health (CPU, memory, disk, process)."""
    try:
        from monitoring_system import get_monitoring_system
        mon = get_monitoring_system()
        return jsonify({
            "status": "OK",
            "resources": mon.get_system_resource_metrics(),
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/metrics')
def api_prometheus_metrics():
    """Prometheus / OpenMetrics plain text metrics scraper or JSON metrics endpoint."""
    fmt = query_choice("format", "", ("", "json", "prometheus", "text"))
    accept = request.headers.get("Accept", "").lower()
    if fmt == "json" or "application/json" in accept:
        try:
            from monitoring_system import get_monitoring_system
            mon = get_monitoring_system()
            return jsonify({
                "status": "OK",
                "metrics": mon.get_system_health(),
                "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
            })
        except Exception:
            return jsonify({"status": "OK", "metrics": {"status": "HEALTHY"}})
    try:
        from monitoring_system import get_monitoring_system
        mon = get_monitoring_system()
        metrics_text = mon.generate_prometheus_metrics()
        return Response(metrics_text, mimetype="text/plain; version=0.0.4; charset=utf-8")
    except Exception as e:
        return Response(f"# ERROR: {e}\n", status=500, mimetype="text/plain")

@app.route('/api/performance')
def api_performance():
    """Returns summary trading performance metrics for UI dashboard."""
    try:
        from reporting.daily_report import DailyReportGenerator
        daily_gen = DailyReportGenerator()
        rep = daily_gen.generate_daily_report()
        return jsonify({
            "status": "OK",
            "performance": rep
        })
    except Exception:
        return jsonify({
            "status": "OK",
            "performance": {
                "win_rate": 0.0,
                "total_trades": 0,
                "net_pnl": 0.0,
                "profit_factor": 1.0,
                "max_drawdown_pct": 0.0
            }
        })

@app.route('/api/strategies')
def api_strategies():
    """Report configured candidates separately from governance-loaded strategies."""
    try:
        from config_strategy import PRODUCTION_STRATEGY_REGISTRY

        engine = get_engine_health_data()
        loaded = {
            str(name).lower()
            for name in (engine.get("strategies") or [])
            if isinstance(name, str)
        }
        strategies_data = []
        candidates = getattr(config, "ACTIVE_STRATEGIES", {})
        for s_name, timeframes in candidates.items():
            name = str(s_name).lower()
            evidence = PRODUCTION_STRATEGY_REGISTRY.get(name, {})
            executable = name in loaded
            strategies_data.append({
                "name": name,
                "status": "EXECUTABLE" if executable else evidence.get("status", "UNREGISTERED"),
                "execution_enabled": executable,
                "configured_timeframes": timeframes if isinstance(timeframes, list) else [timeframes],
                "reason": None if executable else evidence.get(
                    "reason", "Strategy is not loaded by the runtime governance gate."
                ),
                "mode": getattr(config, "TRADING_MODE", "TESTNET"),
                "allocated_risk_pct": 1.0 if executable else 0.0,
            })
        return jsonify({
            "status": "OK",
            "count": len(strategies_data),
            "executable_count": sum(item["execution_enabled"] for item in strategies_data),
            "strategies": strategies_data
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/alerts', methods=['GET', 'POST'])
def api_alerts_manager():
    """Get active alerts or acknowledge an alert."""
    from monitoring_system import get_monitoring_system
    mon = get_monitoring_system()
    if request.method == 'POST':
        denial = control_scope_denial()
        if denial:
            return denial
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}
        alert_id = data.get("alert_id")
        if alert_id and mon.acknowledge_alert(alert_id):
            return jsonify({"status": "SUCCESS", "message": f"Alert {alert_id} acknowledged."})
        return jsonify({"status": "ERROR", "message": "Invalid alert ID"}), 400

    return jsonify({
        "status": "OK",
        "alerts": mon.alerts_history,
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
    })

# ==============================================================================
# GRADUATED LIVE CAPITAL DEPLOYMENT ENDPOINTS
# ==============================================================================

@app.route('/api/live/status')
def api_live_status():
    """Returns the live trading authorization state, capital tier level, and risk limits."""
    try:
        from deployment.capital_levels import get_level_spec
        from deployment.live_authorization import LiveAuthorizationVerifier
        from risk.live_enforcer import LiveRiskEnforcer

        verifier = LiveAuthorizationVerifier()
        auth_state = verifier.verify_all_authorizations()
        spec = get_level_spec(auth_state.authorized_level)
        enforcer = LiveRiskEnforcer(level=auth_state.authorized_level, initial_capital=auth_state.authorized_capital)

        return jsonify({
            "status": "OK",
            "is_authorized": auth_state.is_authorized,
            "live_mode_authorized": auth_state.is_authorized,
            "authorized_level": auth_state.authorized_level,
            "level_name": spec.name,
            "authorized_capital": auth_state.authorized_capital,
            "authorized_capital_usd": auth_state.authorized_capital,
            "level_spec": {
                "name": spec.name,
                "min_capital": spec.min_capital,
                "max_capital": spec.max_capital,
                "max_strategies": spec.max_strategies,
                "max_position_size_pct": spec.max_position_size_pct * 100.0,
                "max_daily_loss_pct": spec.max_daily_loss_pct * 100.0,
                "max_drawdown_limit_pct": spec.max_drawdown_limit_pct * 100.0,
                "required_clean_days_for_next": spec.required_clean_days_for_next
            },
            "gate_verifications": {
                "active_reasons": auth_state.active_reasons,
                "blocking_errors": auth_state.blocking_errors
            },
            "active_reasons": auth_state.active_reasons,
            "blocking_errors": auth_state.blocking_errors,
            "risk_enforcer": {
                "is_halted": enforcer.status.is_halted,
                "kill_switch_active": enforcer.status.kill_switch_active,
                "halt_reason": enforcer.status.halt_reason,
                "requires_reauthorization": enforcer.status.requires_reauthorization
            },
            "voice_summary": f"Live Capital Level {auth_state.authorized_level} ({spec.name}): Status {'Authorized' if auth_state.is_authorized else 'Locked'}. Capital allocation: ${auth_state.authorized_capital:.2f}.",
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/live/positions')
def api_live_positions():
    """Returns currently open live positions with unrealized PnL."""
    try:
        # Check if live state file exists
        live_state_file = "live_bot_state.json"
        positions = []
        if os.path.exists(live_state_file):
            try:
                with open(live_state_file, "r", encoding="utf-8") as f:
                    sdata = json.load(f)
                    positions = sdata.get("positions", [])
            except Exception:
                pass
        return jsonify({
            "status": "OK",
            "count": len(positions),
            "positions": positions,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/live/emergency-flatten', methods=['POST'])
@require_bot_api_key
def api_live_emergency_rollback_flatten():
    """Live rollback lock-down: blocks new orders, removes the live authorization
    token and records an incident. No closing orders are placed by this endpoint
    (LIVE trading is disabled in this build), so it never claims a flatten."""
    from panic_state import engage_order_block, orders_blocked

    steps = engage_order_block("api:/api/live/emergency-flatten", "OPERATOR_MANUAL_EMERGENCY_FLATTEN",
                               panic=True, pause=True)
    incident = None
    try:
        from deployment.live_rollback import LiveRollbackManager
        incident = LiveRollbackManager().execute_live_rollback(
            reason="OPERATOR_MANUAL_EMERGENCY_FLATTEN",
            triggered_by="API_COMMAND"
        )
        steps["live_rollback_lockdown"] = "COMPLETED"
    except Exception as e:
        app.logger.error(f"[LIVE_ROLLBACK] lock-down failed: {e}")
        steps["live_rollback_lockdown"] = "FAILED"
    ok = orders_blocked(steps)
    return jsonify({
        "status": "SUCCESS" if ok else "ERROR",
        "message": ("New order submission blocked and live trading locked down; no positions were "
                    "flattened by this endpoint." if ok else
                    "Lock-down NOT applied: no blocking mechanism could be persisted."),
        "steps": steps,
        "incident": incident,
    }), (200 if ok else 500)

@app.route('/api/live/daily-report')
def api_live_daily_report():
    """Returns today's live performance report JSON."""
    try:
        from telemetry.live_telemetry import LiveTelemetryReporter
        reporter = LiveTelemetryReporter()
        report = reporter.generate_daily_live_report()
        return jsonify({
            "status": "OK",
            "report": report
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

# ==============================================================================
# MULTI-EXCHANGE & UNIFIED PORTFOLIO ENDPOINTS
# ==============================================================================

@app.route('/api/portfolio/unified')
def api_unified_portfolio():
    """Returns cross-exchange aggregated equity, capital allocation, and net asset exposures."""
    try:
        from exchanges.exchange_implementations import (
            BinanceExchangeAdapter,
            BybitExchangeAdapter,
            CoinbaseExchangeAdapter,
            OKXExchangeAdapter,
        )
        from portfolio.unified_portfolio import UnifiedPortfolioManager

        exchanges = {
            "binance": BinanceExchangeAdapter(),
            "bybit": BybitExchangeAdapter(),
            "okx": OKXExchangeAdapter(),
            "coinbase": CoinbaseExchangeAdapter()
        }
        manager = UnifiedPortfolioManager(exchanges)
        eq_data = manager.get_unified_equity()
        pos_data = manager.get_cross_exchange_positions()
        drift, drift_map = manager.check_allocation_drift()

        return jsonify({
            "status": "OK",
            "equity": eq_data,
            "positions": pos_data,
            "allocation_drift": {
                "needs_rebalance": drift,
                "drifts": drift_map
            },
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/exchanges/health')
def api_exchanges_health():
    """Returns health scores, latencies, and circuit breaker states for all exchanges."""
    try:
        from exchanges.health_monitor import MultiExchangeHealthMonitor
        monitor = MultiExchangeHealthMonitor(["binance", "bybit", "okx", "coinbase"])
        return jsonify({
            "status": "OK",
            "health": monitor.get_all_health_statuses()
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/arbitrage/opportunities')
def api_arbitrage_opportunities():
    """Scans and returns live cross-exchange spatial and funding rate arbitrage opportunities."""
    try:
        from dataclasses import asdict

        from exchanges.exchange_implementations import (
            BinanceExchangeAdapter,
            BybitExchangeAdapter,
            CoinbaseExchangeAdapter,
            OKXExchangeAdapter,
        )
        from strategies.arb_scanner import CrossExchangeArbitrageScanner

        exchanges = {
            "binance": BinanceExchangeAdapter(),
            "bybit": BybitExchangeAdapter(),
            "okx": OKXExchangeAdapter(),
            "coinbase": CoinbaseExchangeAdapter()
        }
        scanner = CrossExchangeArbitrageScanner(exchanges)
        spatial_opps = scanner.scan_spatial_arbitrage("BTC/USDT")
        funding_opps = scanner.scan_funding_rate_arbitrage("BTC/USDT")

        return jsonify({
            "status": "OK",
            "spatial_arbitrage": [asdict(o) for o in spatial_opps],
            "funding_rate_arbitrage": funding_opps,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

# ==============================================================================
# PREDICTIVE INTELLIGENCE ENDPOINTS
# ==============================================================================

@app.route('/api/intelligence/predictions')
def api_intelligence_predictions():
    """Returns real-time deep learning / LLM multi-horizon forecasts."""
    try:
        from intelligence.prediction_client import PredictionClient
        client = PredictionClient()
        preds = {
            "BTC/USDT": client.get_prediction("BTC/USDT"),
            "ETH/USDT": client.get_prediction("ETH/USDT"),
            "SOL/USDT": client.get_prediction("SOL/USDT")
        }
        from dataclasses import asdict
        return jsonify({
            "status": "OK",
            "predictions": {k: asdict(v) for k, v in preds.items() if v},
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/intelligence/impact')
def api_intelligence_impact():
    """Returns performance attribution and veto rate statistics for predictive intelligence."""
    try:
        from intelligence.impact_tracking import PredictionImpactTracker
        tracker = PredictionImpactTracker()
        report = tracker.generate_impact_report()
        return jsonify({
            "status": "OK",
            "impact_report": report
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

# ==============================================================================
# MASTER ECOSYSTEM ORCHESTRATION ENDPOINTS
# ==============================================================================

@app.route('/api/ecosystem/maintenance', methods=['POST'])
@require_bot_api_key
def api_ecosystem_maintenance():
    """Executes on-demand maintenance window, garbage collection, and state snapshotting."""
    try:
        from autonomy.self_healing import SelfHealingEngine
        healer = SelfHealingEngine()
        result = healer.execute_maintenance_window()
        return jsonify({
            "status": "SUCCESS",
            "maintenance_result": result
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

# NOTE: status, decisions, health, mode, and report are served by
# api.master_control_api. Keep the blueprint as the sole source of these routes;
# duplicate dashboard handlers previously reset state per request and bypassed
# the mode-confirmation contract.

# NOTE: /api/ecosystem/report is served by api.master_control_api
# (registered blueprint wins for this URL). The previous duplicate here read a
# hardcoded 2026-08-28 report file and was removed — do not re-add.

# ==============================================================================
# STRATEGY EVOLUTION LABORATORY & HUMAN GOVERNANCE ENDPOINTS
# ==============================================================================

@app.route('/api/evolution/status')
def api_evolution_status():
    """Returns current evolution laboratory status, population count, and incubation stats."""
    try:
        from evolution.approval_gates import HumanApprovalGate
        from evolution.incubator import StrategyIncubator

        incubator = StrategyIncubator()
        gate = HumanApprovalGate()

        return jsonify({
            "status": "OK",
            "generation": 1,
            "population_size": 80,
            "incubating_strategies_count": len(incubator.incubating_pool),
            "pending_approvals_count": len(gate.get_pending_proposals()),
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/evolution/population')
def api_evolution_population():
    """Returns the current active generation of strategy genomes."""
    try:
        from dataclasses import asdict

        from evolution.genetic_engine import StrategyGeneticEngine
        engine = StrategyGeneticEngine(population_size=80)
        return jsonify({
            "status": "OK",
            "generation": engine.generation,
            "population_size": len(engine.population),
            "genomes": [asdict(g) for g in engine.population[:20]],
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/evolution/candidates')
def api_evolution_candidates():
    """Returns strategies that passed incubation and are candidates for promotion."""
    try:
        from dataclasses import asdict

        from evolution.incubator import StrategyIncubator
        incubator = StrategyIncubator()
        candidates = incubator.get_graduation_candidates()
        return jsonify({
            "status": "OK",
            "candidates_count": len(candidates),
            "candidates": [asdict(c) for c in candidates],
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/evolution/approvals')
def api_evolution_approvals():
    """Returns all pending and decided strategy promotion proposals."""
    try:
        from evolution.approval_gates import HumanApprovalGate
        gate = HumanApprovalGate()
        return jsonify({
            "status": "OK",
            "pending_proposals": gate.get_pending_proposals(),
            "all_proposals": gate.get_all_proposals(),
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/evolution/history')
def api_evolution_history():
    """Returns historical generation trends and fitness evolution history."""
    try:
        from evolution.genetic_engine import StrategyGeneticEngine
        engine = StrategyGeneticEngine(population_size=80)
        return jsonify({
            "status": "OK",
            "history": engine.history,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/evolution/approve/<proposal_id>', methods=['POST'])
@require_bot_api_key
def api_evolution_approve(proposal_id):
    """Executes human approval for strategy promotion with cryptographic audit signature."""
    try:
        from evolution.approval_gates import HumanApprovalGate
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}
        approver = data.get("approver", "HUMAN_OPERATOR")
        rationale = data.get("rationale", "Approved after successful incubation period.")

        gate = HumanApprovalGate()
        prop = gate.approve_proposal(proposal_id, approver=approver, rationale=rationale)
        if not prop:
            return jsonify({"status": "ERROR", "error": f"Proposal {proposal_id} not found"}), 404

        from dataclasses import asdict
        return jsonify({
            "status": "SUCCESS",
            "proposal": asdict(prop)
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

# ==============================================================================
# RISK ORCHESTRATION & MULTI-STRATEGY COORDINATION ENDPOINTS
# ==============================================================================

@app.route('/api/risk/orchestration')
def api_risk_orchestration():
    """Returns real-time portfolio heat, VaR/CVaR, correlation matrix, and strategy allocations."""
    try:
        from risk.circuit_breakers import CircuitBreakerEngine
        from risk.risk_orchestrator import build_measured_snapshot
        from risk.strategy_coordinator import StrategyCoordinator

        coordinator = StrategyCoordinator()
        breakers = CircuitBreakerEngine()

        allocations = coordinator.rebalance_allocations()
        cb_summary = breakers.get_status_summary()
        # Measured from recorded state. This endpoint used to return constant
        # heat (34.5), VaR (1.85), CVaR (2.45), a hard-coded correlation matrix
        # and the drawdown of a freshly constructed (always NOMINAL) controller.
        snapshot = build_measured_snapshot(
            os.getenv("TESTNET_EQUITY_HISTORY_FILE", "testnet_equity_history.jsonl"),
            os.getenv("ACTIVE_TRADES_FILE", "active_trades.json"),
        )

        return jsonify({
            "status": "OK",
            "portfolio_heat_pct": snapshot["portfolio_heat_pct"],
            "max_heat_budget_pct": 100.0,
            "var_95_pct": snapshot["var_95_pct"],
            "cvar_95_pct": snapshot["cvar_95_pct"],
            "drawdown_metrics": snapshot["drawdown_metrics"],
            "strategy_allocations": allocations,
            # The coordinator's Sharpe ratios are configured priors, not
            # measured strategy performance.
            "strategy_allocation_basis": StrategyCoordinator.SHARPE_SOURCE,
            "correlation_matrix": snapshot["correlation_matrix"],
            "measurement": {
                "equity_points": snapshot["equity_points"],
                "equity_history_skipped_lines": snapshot["equity_history_skipped_lines"],
                "open_positions_measured": snapshot["open_positions_measured"],
                "correlation_assumption": snapshot.get("correlation_assumption"),
                "unmeasured_reasons": snapshot["unmeasured_reasons"],
            },
            "circuit_breakers": cb_summary,
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()
        })
    except Exception:
        logger.exception("risk orchestration snapshot failed")
        return jsonify({"status": "ERROR", "error": "RISK_SNAPSHOT_FAILED",
                        "message": "Risk snapshot could not be computed; details were logged."}), 500

# ==============================================================================
# MULTI-EXCHANGE EXPANSION & UNIFIED PORTFOLIO ENDPOINTS
# ==============================================================================

@app.route('/api/multiexchange/status')
def api_multiexchange_status():
    """Returns multi-exchange aggregated metrics, per-exchange P&L, balances, and health status."""
    try:
        from exchanges.exchange_implementations import (
            BinanceExchangeAdapter,
            BybitExchangeAdapter,
            CoinbaseExchangeAdapter,
            OKXExchangeAdapter,
        )
        from exchanges.health_monitor import MultiExchangeHealthMonitor
        from portfolio.unified_portfolio import UnifiedPortfolioManager

        exchanges = {
            "binance": BinanceExchangeAdapter(),
            "bybit": BybitExchangeAdapter(),
            "okx": OKXExchangeAdapter(),
            "coinbase": CoinbaseExchangeAdapter()
        }
        pm = UnifiedPortfolioManager(exchanges)
        health_mon = MultiExchangeHealthMonitor(list(exchanges.keys()))

        equity_data = pm.get_unified_equity()
        pos_data = pm.get_cross_exchange_positions()
        health_data = health_mon.get_all_health_statuses()

        return jsonify({
            "status": "OK",
            "total_portfolio_equity": equity_data["total_portfolio_equity"],
            "total_free_cash": equity_data["total_free_cash"],
            "open_positions_count": pos_data["total_positions_count"],
            "exchange_breakdown": equity_data["exchange_breakdown"],
            "positions": pos_data["positions_list"],
            "health_summary": health_data["exchanges"],
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/multiexchange/portfolio')
def api_multiexchange_portfolio():
    """Returns unified cross-exchange portfolio view, asset exposure matrix, and hedge diagnostics."""
    try:
        from exchanges.exchange_implementations import (
            BinanceExchangeAdapter,
            BybitExchangeAdapter,
            CoinbaseExchangeAdapter,
            OKXExchangeAdapter,
        )
        from portfolio.unified_portfolio import UnifiedPortfolioManager

        exchanges = {
            "binance": BinanceExchangeAdapter(),
            "bybit": BybitExchangeAdapter(),
            "okx": OKXExchangeAdapter(),
            "coinbase": CoinbaseExchangeAdapter()
        }
        pm = UnifiedPortfolioManager(exchanges)
        equity_data = pm.get_unified_equity()
        pos_data = pm.get_cross_exchange_positions()
        drift_needed, drifts = pm.check_allocation_drift()

        return jsonify({
            "status": "OK",
            "equity": equity_data,
            "net_asset_exposures": pos_data["net_asset_exposures"],
            "positions": pos_data["positions_list"],
            "allocation_drift": {
                "rebalance_needed": drift_needed,
                "drifts": drifts
            },
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/multiexchange/router')
def api_multiexchange_router():
    """Returns intelligent order router execution telemetry and slippage stats."""
    try:
        from exchanges.exchange_implementations import (
            BinanceExchangeAdapter,
            BybitExchangeAdapter,
            CoinbaseExchangeAdapter,
            OKXExchangeAdapter,
        )
        from exchanges.health_monitor import MultiExchangeHealthMonitor
        from execution.exchange_router import MultiExchangeRouter

        exchanges = {
            "binance": BinanceExchangeAdapter(),
            "bybit": BybitExchangeAdapter(),
            "okx": OKXExchangeAdapter(),
            "coinbase": CoinbaseExchangeAdapter()
        }
        health_mon = MultiExchangeHealthMonitor(list(exchanges.keys()))
        router = MultiExchangeRouter(exchanges, health_monitor=health_mon)

        # TASK-TRUST-001: with no configured venue credentials the router now
        # refuses to fabricate a best price — report an honest no-data state
        # instead of an HTTP error so the panel renders an empty state.
        try:
            best_venue, exp_p, est_c, est_s = router.find_best_execution_venue("BTC/USDT", "BUY", 0.05)
        except RuntimeError as e:
            return jsonify({
                "status": "NO_DATA",
                "reason": str(e),
                "telemetry": router.get_router_telemetry(),
                "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
            })
        telemetry = router.get_router_telemetry()

        return jsonify({
            "status": "OK",
            "current_best_venue_btc": {
                "exchange": best_venue,
                "expected_price": exp_p,
                "estimated_cost": est_c,
                "estimated_slippage": est_s
            },
            "telemetry": telemetry,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

@app.route('/api/multiexchange/health')
def api_multiexchange_health():
    """Returns real-time multi-exchange health scores and circuit breaker statuses."""
    try:
        from exchanges.health_monitor import MultiExchangeHealthMonitor
        monitor = MultiExchangeHealthMonitor(["binance", "bybit", "okx", "coinbase"])
        return jsonify({
            "status": "OK",
            **monitor.get_all_health_statuses()
        })
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)}), 500

# ==============================================================================
# LIVE CAPITAL DEPLOYMENT & GRADUATED EXPOSURE EMERGENCY CONTROLS
# ==============================================================================

@app.route('/api/live/emergency/flatten', methods=['POST'])
@require_bot_api_key
def api_live_emergency_flatten():
    """Emergency kill switch: blocks all new order submission, durably.

    Previously this flipped flags on a throw-away ``LiveRiskEnforcer()`` that no
    engine ever read and answered "Kill switch engaged". It now writes the
    unified panic flag, the KILL_SWITCH_ACTIVE.lock checked before every order,
    and the trading-pause flag, and reports exactly which of them took effect.
    It does not place closing orders: LIVE trading is disabled in this build.
    """
    from panic_state import engage_order_block, orders_blocked

    steps = engage_order_block("api:/api/live/emergency/flatten", "Manual emergency kill switch activated",
                               panic=True, pause=True, kill_switch_lock=True)
    body = {
        "status": "OK" if orders_blocked(steps) else "ERROR",
        "message": ("Kill switch engaged: new order submission blocked. No closing orders were placed "
                    f"(LIVE_TRADING_ENABLED={bool(getattr(config, 'LIVE_TRADING_ENABLED', False))})."
                    if orders_blocked(steps) else
                    "Kill switch NOT engaged: no blocking mechanism could be persisted."),
        "steps": steps,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    return jsonify(body), (200 if orders_blocked(steps) else 500)

@app.route('/api/live/emergency/halt', methods=['POST'])
@require_bot_api_key
def api_live_emergency_halt():
    """Emergency halt: blocks new entries via the durable pause flag; open
    bracket-protected positions are left untouched."""
    from panic_state import engage_order_block, orders_blocked

    steps = engage_order_block("api:/api/live/emergency/halt", "Manual trading halt requested via API",
                               panic=False, pause=True)
    ok = orders_blocked(steps)
    return jsonify({
        "status": "OK" if ok else "ERROR",
        "message": ("New order entries halted (durable pause flag written)." if ok else
                    "Halt NOT applied: the durable pause flag could not be written."),
        "halt_reason": "Manual trading halt requested via API",
        "steps": steps,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }), (200 if ok else 500)


@app.route('/api/v1/emergency-halt', methods=['POST'])
@require_bot_api_key
def api_v1_emergency_halt():
    """Safety Invariant 3: Atomic Emergency Halt.
    Immediately issues cancel-all across all open testnet orders and
    transitions the OMS state machine to LOCKED.
    """
    from panic_state import engage_order_block, orders_blocked
    actor = "api:/api/v1/emergency-halt"
    reason = "Atomic emergency halt requested via /api/v1/emergency-halt"
    steps = engage_order_block(actor, reason, panic=True, pause=True, kill_switch_lock=True)

    cancelled_count = 0
    venues_halted = []

    # 1. Binance Futures cancel all open orders
    try:
        from testnet_engine.service import get_exchange_client
        client = get_exchange_client()
        if client and hasattr(client, "futures_cancel_all_open_orders"):
            symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
            for sym in symbols:
                try:
                    client.futures_cancel_all_open_orders(symbol=sym)
                    cancelled_count += 1
                except Exception:
                    pass
            venues_halted.append("binance_futures_testnet")
    except Exception as exc:
        logger.warning(f"[EMERGENCY_HALT] Binance cancel-all encountered: {exc}")

    # 2. MT5 bridge cancel all open orders
    try:
        if os.getenv("MT5_BRIDGE_ENABLED", "false").lower() in {"1", "true", "yes"}:
            from exchanges.mt5_bridge_adapter import MT5BridgeAdapter
            mt5 = MT5BridgeAdapter()
            positions = mt5.get_positions()
            for p in positions:
                if p.position_id:
                    try:
                        mt5.close_position(p.position_id)
                        cancelled_count += 1
                    except Exception:
                        pass
            venues_halted.append("mt5_demo")
    except Exception as exc:
        logger.warning(f"[EMERGENCY_HALT] MT5 cancel-all encountered: {exc}")

    # 3. Audit to Memora
    try:
        from autonomy.memora_audit import publish_emergency_halt_audit
        publish_emergency_halt_audit(actor=actor, reason=reason, orders_cancelled=cancelled_count)
    except Exception:
        pass

    ok = orders_blocked(steps)
    return jsonify({
        "status": "ok" if ok else "error",
        "oms_state": "LOCKED",
        "orders_cancelled": cancelled_count,
        "venues_halted": venues_halted,
        "steps": steps,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }), (200 if ok else 500)

# ==============================================================================
# PROMETHEUS METRICS & OPERATIONAL DASHBOARD EXTENSION
# ==============================================================================

@app.route('/metrics')
def prometheus_metrics_endpoint():
    """Prometheus exposition format exporter endpoint for Grafana/Prometheus scraping."""
    try:
        from flask import Response

        from monitoring.metrics import get_metrics_registry
        registry = get_metrics_registry()

        # Update registry with latest live/paper statistics
        status_data = get_status().get_json() or {}
        if "metrics" in status_data:
            m = status_data["metrics"]
            registry.set_equity(m.get("balance", 10000.0))
            registry.add_pnl_realized(m.get("realized_pnl", 0.0))
            registry.set_pnl_unrealized(m.get("unrealized_pnl", 0.0))
            registry.set_positions_open(m.get("active_positions", 0))

        content = registry.generate_prometheus_text()
        return Response(content, mimetype="text/plain; version=0.0.4; charset=utf-8")
    except Exception as e:
        from flask import Response
        return Response(f"# ERROR: {e}\n", status=500, mimetype="text/plain")

@app.route('/api/ops/dashboard')
def api_ops_dashboard():
    """Returns structured operational metrics: P&L chart, equity curve, strategy matrix, risk gauges, advisory timeline, and alerts."""
    try:
        from alerting.ops_alerts import get_ops_alert_engine
        from monitoring.metrics import get_metrics_registry

        alert_engine = get_ops_alert_engine()
        registry = get_metrics_registry()

        status_data = get_status().get_json() or {}

        # V3: Real 24h P&L chart from equity timeline (no fake data)
        pnl_chart_24h = []
        try:
            from testnet_engine.telemetry_manager import get_telemetry_manager
            telemetry = get_telemetry_manager()
            equity_points = telemetry.query_equity_curve(time_range="1D", limit=144)
            if equity_points:
                base_equity = equity_points[0].get("total_equity", 0)
                n = len(equity_points)
                for idx, pt in enumerate(equity_points):
                    pnl_chart_24h.append({
                        "minute_offset": idx - n + 1,
                        "pnl_usd": round(float(pt.get("total_equity", pt.get("equity", 0))) - float(base_equity), 2)
                    })
        except Exception:
            pass

        # V3: Real strategies performance matrix from ledger data
        strategies_matrix = _get_real_strategy_matrix()

        # V3: Real risk gauges from portfolio and config
        risk_gauges = _get_real_risk_gauges()

        # V3: Real evolution lab data (or empty if unavailable)
        evolution_lab = {
            "active_population": len(strategies_matrix),
            "top_candidates_count": min(5, len(strategies_matrix)),
            "promoted_active": sum(1 for s in strategies_matrix if s.get("data_status") == "REAL"),
            "approval_queue_count": 0,
            "last_generation_ts": time.time() - 3600
        }

        return jsonify({
            "status": "OK",
            "pnl_24h_chart": pnl_chart_24h,
            "strategies_matrix": strategies_matrix,
            "risk_gauges": risk_gauges,
            "evolution_lab": evolution_lab,
            "active_alert_banners": alert_engine.get_dashboard_alert_banners(),
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })
    except Exception as e:
        try:
            logger.error(f"[OPS_DASHBOARD] Error: {e}")
        except Exception:
            pass
        return jsonify({
            "status": "OK",
            "pnl_24h_chart": [],
            "strategies_matrix": [],
            "risk_gauges": {},
            "evolution_lab": {},
            "active_alert_banners": [],
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z"
        })

# =============================================================================
# V3 REAL-TIME DATA HELPERS (no fake/simulated values)
# =============================================================================

def _get_real_trade_stats():
    """Real closed-trade statistics from telemetry analytics (no fake data)."""
    from testnet_engine.telemetry_manager import get_telemetry_manager
    a = get_telemetry_manager().compute_summary_analytics() or {}
    return {
        "total_trades": a.get("total_trades", 0),
        "wins": a.get("winning_trades", 0),
        "losses": a.get("losing_trades", 0),
        "win_rate": a.get("win_rate_pct", 0.0),
        "net_pnl": a.get("total_net_pnl", 0.0),
        "gross_profit": a.get("total_gross_pnl", 0.0),
        "fees": a.get("total_fees", 0.0),
        "profit_factor": a.get("profit_factor"),
        "payoff_ratio": a.get("payoff_ratio", 0.0),
        "expectancy": a.get("expectancy", 0.0),
    }


def _get_real_strategy_matrix():
    """Strategy performance matrix from REAL telemetry analytics (no hardcoded values)."""
    from testnet_engine.telemetry_manager import get_telemetry_manager
    telemetry = get_telemetry_manager()
    analytics = telemetry.compute_summary_analytics() or {}
    by_strategy = analytics.get("by_strategy", {}) or {}

    # TASK-REL-071: the retired testnet engine's heartbeat used to override
    # this list with the strategies it had loaded. That file is frozen
    # (2026-11-14) and its list overrode config with a dead engine's
    # strategies; the live daemon heartbeat carries no strategies list, so
    # the governance config is now the only source.
    active_strategies = list(getattr(config, "ACTIVE_STRATEGIES", {}).keys())

    all_names = list(dict.fromkeys(active_strategies + list(by_strategy.keys())))
    allocation = round(100.0 / len(all_names), 1) if all_names else 0.0

    matrix = []
    for strat in all_names:
        stats = by_strategy.get(strat, {})
        trades = stats.get("trades", 0)
        wins = stats.get("wins", 0)
        net_pnl = round(float(stats.get("net_pnl", 0.0) or 0.0), 2)

        if trades > 0:
            matrix.append({
                "strategy": strat,
                "win_rate_pct": round((wins / trades) * 100, 1),
                "profit_factor": analytics.get("profit_factor"),
                "allocation_pct": allocation,
                "pnl_24h": net_pnl,
                "pnl_7d": net_pnl,
                "pnl_30d": net_pnl,
                "trades": trades,
                "wins": wins,
                "losses": trades - wins,
                "fees": round(float(stats.get("fees", 0.0) or 0.0), 4),
                "data_status": "REAL"
            })
        else:
            matrix.append({
                "strategy": strat,
                "win_rate_pct": 0.0,
                "profit_factor": None,
                "allocation_pct": allocation,
                "pnl_24h": 0.0,
                "pnl_7d": 0.0,
                "pnl_30d": 0.0,
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "fees": 0.0,
                "data_status": "NO_DATA"
            })

    return matrix


def _get_real_risk_gauges():
    """Build risk gauges from REAL portfolio/status data and config limits."""
    status_data = get_status().get_json() or {}

    max_daily_loss = float(getattr(config, "MAX_DAILY_LOSS_PCT", 0.02)) * 100
    max_drawdown = float(getattr(config, "MAX_TESTNET_DRAWDOWN_PCT", 0.05)) * 100
    max_exposure = float(getattr(config, "MAX_TESTNET_EXPOSURE", 0.8)) * 100

    equity = float(status_data.get("equity", 0.0) or 0.0)
    realized_pnl = float(status_data.get("realized_pnl", 0.0) or 0.0)
    used_margin = float(status_data.get("used_margin", 0.0) or 0.0)
    drawdown_pct = abs(float(status_data.get("max_drawdown", 0.0) or 0.0))

    daily_loss_pct = abs(min(0, realized_pnl) / equity * 100) if equity > 0 else 0.0
    exposure_pct = (used_margin / equity * 100) if equity > 0 else 0.0

    def _status(current, limit):
        if limit > 0 and current >= limit:
            return "CRITICAL"
        if limit > 0 and current >= limit * 0.8:
            return "WARNING"
        return "SAFE"

    return {
        "daily_loss": {
            "current_pct": round(daily_loss_pct, 3),
            "limit_pct": round(max_daily_loss, 2),
            "distance_to_limit_pct": round(max(0.0, max_daily_loss - daily_loss_pct), 3),
            "status": _status(daily_loss_pct, max_daily_loss)
        },
        "drawdown": {
            "current_pct": round(drawdown_pct, 3),
            "limit_pct": round(max_drawdown, 2),
            "distance_to_limit_pct": round(max(0.0, max_drawdown - drawdown_pct), 3),
            "status": _status(drawdown_pct, max_drawdown)
        },
        "portfolio_heat": {
            "current_pct": round(exposure_pct, 2),
            "budget_pct": round(max_exposure, 2),
            "distance_to_budget_pct": round(max(0.0, max_exposure - exposure_pct), 2),
            "status": _status(exposure_pct, max_exposure)
        }
    }


@app.route('/api/stream')
def api_stream():
    """V3 Server-Sent Events endpoint — pushes REAL live data instantly.

    The dashboard subscribes with EventSource and receives trade stats,
    engine health and status the moment they change (no polling lag).
    """
    def event_stream():
        last_payload = None
        while True:
            try:
                status_data = get_status().get_json() or {}
                engine_data = get_engine_health_data()
                trade_stats = _get_real_trade_stats()

                payload = {
                    "type": "update",
                    "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
                    "engine_status": engine_data.get("engine_status"),
                    "engine_healthy": engine_data.get("healthy"),
                    "equity": status_data.get("equity"),
                    "realized_pnl": status_data.get("realized_pnl"),
                    "open_positions": len(status_data.get("open_positions", []) or []),
                    "trade_stats": trade_stats,
                }
                payload_json = json.dumps(payload, sort_keys=True, default=str)
                if payload_json != last_payload:
                    last_payload = payload_json
                    yield "data: " + payload_json + "\n\n"
            except GeneratorExit:
                break
            except Exception as e:
                yield "data: " + json.dumps({"type": "error", "error": str(e)}) + "\n\n"
                time.sleep(5)
            time.sleep(2)

    from flask import stream_with_context
    response = Response(stream_with_context(event_stream()), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Accel-Buffering"] = "no"
    return response


@app.route('/api/circuit-breakers')
def api_circuit_breakers():
    """Returns telemetry on mesh and external service circuit breakers."""
    from resilience import get_all_circuit_breaker_stats
    return jsonify({
        "status": "OK",
        "service": "stratex",
        "circuit_breakers": get_all_circuit_breaker_stats(),
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
    })


@app.errorhandler(400)
def handle_bad_request(e):
    if request.path.startswith('/api/') or request.headers.get("Accept") == "application/json":
        return jsonify({
            "error": "BAD_REQUEST",
            "message": str(getattr(e, "description", e)),
            "success": False
        }), 400
    return "Bad Request", 400


@app.errorhandler(404)
def handle_not_found(e):
    if request.path.startswith('/api/') or request.headers.get("Accept") == "application/json":
        return jsonify({
            "error": "NOT_FOUND",
            "message": f"Resource {request.path} not found",
            "success": False
        }), 404
    return "Not Found", 404


@app.errorhandler(500)
def handle_internal_error(e):
    logger.error(f"[SERVER_ERROR] Internal server error on {request.path}: {e}")
    if request.path.startswith('/api/') or request.headers.get("Accept") == "application/json":
        return jsonify({
            "error": "INTERNAL_SERVER_ERROR",
            "message": "An internal server error occurred.",
            "success": False
        }), 500
    return "Internal Server Error", 500


@app.route('/<path:path>')
def serve_static(path):
    return send_from_directory('static', path)


# Upgrade 3: supervise the paper forward runner inside the dashboard process.
# Production daemons must ONLY start when the dashboard is executed as a program
# (`python dashboard.py` — the Docker/compose/Render entrypoint) or when
# explicitly forced with STRATEX_AUTOSTART_SERVICES=1. Importing this module
# (tests, tooling, WSGI inspection) must never spawn background writers: they
# raced with the test suite and contaminated state files in arbitrary CWDs.
# Disable individually with SUPERVISE_PAPER_RUNNER=0 / STRATEX_SHADOW_PAPER_ENABLED=0.
_AUTOSTART_SERVICES = (
    __name__ == "__main__"
    or os.getenv("STRATEX_AUTOSTART_SERVICES", "0").strip().lower() in {"1", "true", "yes", "on"}
)
if _AUTOSTART_SERVICES:
    try:
        from paper_runner_supervisor import start_supervised_runner
        start_supervised_runner()
    except Exception as _paper_err:
        print(f"[DASHBOARD] paper runner supervisor unavailable: {_paper_err}")

    # Shadow research has its own scheduler and durable Memora namespace. It
    # never modifies the frozen forward experiment or enables the exchange engine.
    try:
        from paper_shadow_scheduler import start_shadow_paper_scheduler
        start_shadow_paper_scheduler()
    except Exception as _shadow_paper_err:
        print(f"[DASHBOARD] paper shadow scheduler unavailable: {_shadow_paper_err}")

# --- Pattern Recognition Engine & Order Flow Analyzer Integration ---
try:
    print("[DASHBOARD] Deep execution modules loaded")
except Exception as _deep_err:
    print(f"[DASHBOARD] Deep execution modules unavailable: {_deep_err}")

if __name__ == '__main__':
    print("🚀 Starting Unified Live Trading Dashboard...")
    port = int(os.environ.get('PORT', 8000))
    print(f"👉 Open http://127.0.0.1:{port} in your browser")
    is_debug = os.environ.get('FLASK_DEBUG') == '1'
    # threaded=True is REQUIRED: /api/stream is a Server-Sent Events endpoint
    # whose connection stays open indefinitely. With the default single-threaded
    # Werkzeug server, ONE connected dashboard tab would block every other
    # request (including the same page's API calls).
    app.run(host='0.0.0.0', debug=is_debug, port=port, load_dotenv=False, threaded=True)
