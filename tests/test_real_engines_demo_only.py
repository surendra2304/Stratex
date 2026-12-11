"""Legacy CCXT order endpoints must not bypass Stratex demo execution policy."""

from flask import Flask

from api.real_engines_routes import real_engines_bp


def test_legacy_ccxt_order_endpoint_is_disabled(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(real_engines_bp)

    def forbidden_engine_access():
        raise AssertionError("disabled endpoint must not construct an exchange")

    monkeypatch.setattr("api.real_engines_routes.get_engines", forbidden_engine_access)
    response = app.test_client().post(
        "/api/v1/engines/ccxt/order",
        json={"exchange": "binance", "symbol": "BTC/USDT", "side": "buy", "amount": 0.001},
    )

    assert response.status_code == 410
    assert response.get_json()["code"] == "direct_execution_disabled"
