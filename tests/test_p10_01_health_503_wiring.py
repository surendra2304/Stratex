"""TASK-P10-01: /health must not 503 a healthy engine over an unobserved flag.

Production evidence (2026-11-29): GET /health on Stratex-Server returned
503 with status "degraded" while the engine was healthy — trading_engine
ok, trading_capable ok — because market_data was "unknown" with detail
MARKET_DATA_NOT_REPORTED. The daemon heartbeat never carried
binance_connected or websocket_connected, and the capability report
required websocket_connected True for market_data "ok".

The multi-venue engine has no websocket: market data arrives over Binance
REST, and get_risk_summary() already observes per-venue connectivity in
venue_health (bool per venue, from a live account read each cycle). The
fix: the daemon heartbeat now reports market_data_transport "rest" plus
binance_connected from that observation (omitted when unobserved —
REL-067), and the capability report treats binance True + transport
"rest" as a connected market-data feed. websocket_connected is never
emitted by this engine: emitting either value would be fabrication.

These tests pin the writer, the capability rule matrix, and the
end-to-end /health payload shape.
"""

import datetime
import json
import os

import pytest

import config
import paper_runner_supervisor
from dashboard import _health_payload, _stratex_capability_report, get_engine_health_data


def _futures_no_paper(monkeypatch):
    """FUTURES mode with the paper runner stubbed stopped."""
    monkeypatch.setattr(
        paper_runner_supervisor,
        "get_status",
        lambda: {"paper_runner_status": "STOPPED", "alive": False},
    )
    monkeypatch.setattr(config, "TRADING_MODE", "FUTURES")


def _daemon_hb(tmp_path, monkeypatch, **overrides):
    hb = {
        "status": "RUNNING",
        "pid": os.getpid(),
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "updated_at": datetime.datetime.utcnow().timestamp(),
        "scan_count": 42,
        "scan_interval_seconds": 0,
        "last_strategy_evaluation": datetime.datetime.utcnow().isoformat() + "Z",
        "last_cycle": {"scanned": 100, "signals": 3, "executed": 0, "errors": 0},
        "total_balance": 1234.5,
        "total_equity": 1250.25,
        "unrealized_pnl": 12.345,
        "realized_pnl": -3.5,
        "open_positions": 3,
        "daily_loss_limit_hit": False,
        "venues": ["binance_futures", "oanda"],
    }
    hb.update(overrides)
    f = tmp_path / "daemon_heartbeat.json"
    f.write_text(json.dumps(hb))
    monkeypatch.setenv("STRATEX_DAEMON_HEARTBEAT_FILE", str(f))
    return f


def _risk_with_venue(healthy):
    return {
        "total_balance": 999.0,
        "total_equity": 1001.0,
        "unrealized_pnl": 2.0,
        "realized_pnl": -1.0,
        "positions": 2,
        "daily_loss_limit_hit": False,
        "venue_health": {"binance_futures": healthy},
    }


class TestDaemonHeartbeatMarketDataFlags:
    """The writer reports the observation; never a fabricated websocket."""

    def _engine(self, tmp_path, monkeypatch, risk):
        from autonomy.run_daemon import StratexTradingEngine

        class _StubEngine:
            venues = {"binance_futures": object(), "oanda": object()}

        eng = StratexTradingEngine.__new__(StratexTradingEngine)
        eng.engine = _StubEngine()
        eng.scan_count = 7
        eng.scan_interval = 0.0
        eng._last_risk_summary = risk
        monkeypatch.setenv("STRATEX_STATE_DIR", str(tmp_path))
        return eng

    def _written_hb(self, tmp_path, monkeypatch, risk):
        eng = self._engine(tmp_path, monkeypatch, risk)
        eng._write_daemon_heartbeat(
            results={"scanned": 10, "signals": 1, "executed": 0, "errors": 0}
        )
        return json.loads((tmp_path / "daemon_heartbeat.json").read_text())

    def test_venue_answered_reports_binance_connected_over_rest(
        self, tmp_path, monkeypatch
    ):
        hb = self._written_hb(tmp_path, monkeypatch, _risk_with_venue(True))

        assert hb["market_data_transport"] == "rest"
        assert hb["binance_connected"] is True
        assert "websocket_connected" not in hb

    def test_venue_down_reports_binance_disconnected(self, tmp_path, monkeypatch):
        hb = self._written_hb(tmp_path, monkeypatch, _risk_with_venue(False))

        assert hb["market_data_transport"] == "rest"
        assert hb["binance_connected"] is False
        assert "websocket_connected" not in hb

    def test_no_venue_observation_omits_the_flag(self, tmp_path, monkeypatch):
        risk = {
            "total_balance": 999.0,
            "total_equity": 1001.0,
            "unrealized_pnl": 2.0,
            "realized_pnl": -1.0,
            "positions": 2,
            "daily_loss_limit_hit": False,
        }
        hb = self._written_hb(tmp_path, monkeypatch, risk)

        # Transport is a static fact about this engine; the flag is an
        # observation and stays omitted (unknown) until one exists.
        assert hb["market_data_transport"] == "rest"
        assert "binance_connected" not in hb
        assert "websocket_connected" not in hb

    def test_dict_form_venue_health_is_accepted(self, tmp_path, monkeypatch):
        risk = _risk_with_venue(True)
        risk["venue_health"] = {"binance_futures": {"ok": True, "checked_at": 0}}
        hb = self._written_hb(tmp_path, monkeypatch, risk)

        assert hb["binance_connected"] is True


def _engine_data(binance, websocket, transport):
    """Minimal engine_data for the capability report's market_data rule."""
    return {
        "healthy": True,
        "engine_status": "ONLINE",
        "engine_source": "multi_venue_daemon",
        "trading_capable": True,
        "capability_reasons": [],
        "binance_connected": binance,
        "websocket_connected": websocket,
        "market_data_transport": transport,
    }


@pytest.mark.parametrize(
    "binance,websocket,transport,state,detail",
    [
        # Websocket path unchanged.
        (True, True, None, "ok", None),
        (True, True, "rest", "ok", None),
        # REST path: binance observed True, no websocket in use.
        (True, None, "rest", "ok", None),
        # Pre-fix heartbeat (no flags at all) stays unknown, not ok.
        (True, None, None, "unknown", "MARKET_DATA_NOT_REPORTED"),
        (None, None, None, "unknown", "MARKET_DATA_NOT_REPORTED"),
        (None, None, "rest", "unknown", "MARKET_DATA_NOT_REPORTED"),
        # A False flag is a real failure even on the REST path.
        (True, False, "rest", "unavailable", "MARKET_DATA_DISCONNECTED"),
        (False, None, "rest", "unavailable", "MARKET_DATA_DISCONNECTED"),
        # Venue down with no transport observation keeps the old shape.
        (False, None, None, "unknown", "MARKET_DATA_NOT_REPORTED"),
    ],
)
def test_market_data_rule_matrix(binance, websocket, transport, state, detail):
    # Only market_data is asserted: the DB probe in a test env returns
    # unconfigured, so the derived status is degraded regardless.
    capabilities, _, _, _, _ = _stratex_capability_report(
        _engine_data(binance, websocket, transport),
        datetime.datetime.utcnow().isoformat() + "Z",
    )
    entry = capabilities["market_data"]
    assert entry["state"] == state
    assert entry.get("detail") == detail


class TestHealthPayloadMarketData:
    """End to end: a fixture heartbeat drives the /health payload."""

    def test_rest_heartbeat_makes_market_data_ok(self, tmp_path, monkeypatch):
        _futures_no_paper(monkeypatch)
        _daemon_hb(
            tmp_path,
            monkeypatch,
            binance_connected=True,
            market_data_transport="rest",
        )

        payload = _health_payload("process_liveness")

        assert payload["capabilities"]["market_data"]["state"] == "ok"
        assert (
            payload["capabilities"]["market_data"]["evidence"]
            == "binance connected over REST, no websocket in use"
        )

    def test_pre_fix_heartbeat_stays_unknown(self, tmp_path, monkeypatch):
        _futures_no_paper(monkeypatch)
        _daemon_hb(tmp_path, monkeypatch)

        payload = _health_payload("process_liveness")

        assert payload["capabilities"]["market_data"]["state"] == "unknown"
        assert (
            payload["capabilities"]["market_data"]["detail"]
            == "MARKET_DATA_NOT_REPORTED"
        )
