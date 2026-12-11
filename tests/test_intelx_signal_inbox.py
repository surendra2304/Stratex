"""IntelX-to-Stratex delivery is authenticated, durable, bounded, and advisory-only."""

from __future__ import annotations

import json

import pytest

from intelligence import intelx_signal_inbox
from intelligence.intelx_signal_inbox import (
    IntelXSignalConflictError,
    IntelXSignalInbox,
    IntelXSignalValidationError,
    normalize_intelx_signal,
)

TEST_API_KEY = "x" * 48


def _notice(run_id: str = "headline-0123456789abcdef", title: str = "Exchange ETF notice"):
    return {
        "event": "research_trade_signal",
        "data": {
            "run_id": run_id,
            "finding_summary": "[FinancialJuice] " + title,
            "category": "general_research_intel",
            "domain": "market_headlines",
            "confidence": 0.72,
            "suggested_assets": ["MARKET_ASSET"],
            "timestamp": "2026-12-08T18:00:00+00:00",
            "research_intel": {
                "sources": [{"title": "FinancialJuice", "url": "https://example.com/news/1"}],
                "headline": {
                    "source_id": "financialjuice_rss",
                    "source_name": "FinancialJuice",
                    "title": title,
                    "url": "https://example.com/news/1",
                    "published_at": "2026-12-08T18:00:00+00:00",
                    "impact": {
                        "score": 62,
                        "tier": "HIGH",
                        "assets": ["BTC"],
                        "direction": "neutral",
                    },
                },
                # Arbitrary fields are deliberately not copied into the inbox.
                "private_token": "must-not-persist",
            },
        },
    }


def test_normalized_headline_is_unverified_and_never_authorizes_a_trade():
    event = normalize_intelx_signal(_notice())

    assert event["evidence_status"] == "unverified_headline"
    assert event["trade_authorized"] is False
    assert event["execution_status"] == "advisory_only"
    assert event["headline"]["impact"]["assets"] == ["BTC"]
    assert "private_token" not in event
    assert "must-not-persist" not in json.dumps(event)


def test_inbox_is_durable_idempotent_and_rejects_run_id_reuse(tmp_path):
    path = tmp_path / "intelx-signals.json"
    first = IntelXSignalInbox(path)
    result, accepted = first.add(_notice())
    duplicate, _ = first.add(_notice())

    assert result == "accepted"
    assert duplicate == "duplicate"
    assert accepted["trade_authorized"] is False
    assert len(IntelXSignalInbox(path).latest()) == 1
    with pytest.raises(IntelXSignalConflictError):
        first.add(_notice(title="Different content with the same run id"))


@pytest.mark.parametrize(
    "mutation",
    [
        lambda body: body["data"].update(confidence=float("nan")),
        lambda body: body["data"].update(run_id="bad id"),
        lambda body: body["data"]["research_intel"]["headline"].update(url="javascript:alert(1)"),
    ],
)
def test_inbox_rejects_malformed_or_unsafe_input(tmp_path, mutation):
    body = _notice()
    mutation(body)
    with pytest.raises(IntelXSignalValidationError):
        IntelXSignalInbox(tmp_path / "signals.json").add(body)


def test_stratex_webhook_requires_friday_scope_and_stores_without_trading(tmp_path, monkeypatch):
    from dashboard import app

    monkeypatch.setenv("STRATEX_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("STRATEX_INTELX_SIGNAL_INBOX_FILE", str(tmp_path / "route-signals.json"))
    monkeypatch.setattr(intelx_signal_inbox, "_default_inbox", None)
    client = app.test_client()

    denied = client.post("/api/v1/webhooks/intelx-signal", json=_notice())
    assert denied.status_code == 401

    response = client.post(
        "/api/v1/webhooks/intelx-signal",
        json=_notice(),
        headers={"X-API-Key": TEST_API_KEY},
    )
    assert response.status_code == 202
    assert response.get_json()["trade_authorized"] is False
    assert response.get_json()["execution_status"] == "advisory_only"

    listed = client.get(
        "/api/v1/intelx/signals",
        headers={"X-API-Key": TEST_API_KEY},
    )
    assert listed.status_code == 200
    assert listed.get_json()["count"] == 1
    assert listed.get_json()["signals"][0]["run_id"] == "headline-0123456789abcdef"
    assert listed.get_json()["signals"][0]["trade_authorized"] is False


def test_stratex_webhook_rejects_oversized_payload_before_parsing(monkeypatch):
    from dashboard import app

    monkeypatch.setenv("STRATEX_API_KEY", TEST_API_KEY)
    response = app.test_client().post(
        "/api/v1/webhooks/intelx-signal",
        data=" " * (64 * 1024 + 1),
        content_type="application/json",
        headers={"X-API-Key": TEST_API_KEY},
    )
    assert response.status_code == 413


def test_public_headline_view_exposes_only_sanitized_unverified_headline_fields(tmp_path, monkeypatch):
    from dashboard import app

    monkeypatch.setenv("STRATEX_INTELX_SIGNAL_INBOX_FILE", str(tmp_path / "public-signals.json"))
    monkeypatch.setattr(intelx_signal_inbox, "_default_inbox", None)
    inbox = IntelXSignalInbox(tmp_path / "public-signals.json")
    headline = _notice()
    headline["data"]["finding_summary"] = "private research narrative"
    headline["data"]["research_intel"]["headline"]["url"] = "https://example.com/news?classification=internal"
    inbox.add(headline)
    general = _notice(run_id="research-0123456789abcdef")
    general["data"]["research_intel"].pop("headline")
    inbox.add(general)

    response = app.test_client().get("/api/v1/public/intelx/headlines")
    assert response.status_code == 200
    data = response.get_json()
    assert data["count"] == 1
    item = data["headlines"][0]
    assert item["headline"]["title"] == "Exchange ETF notice"
    assert item["headline"]["source_name"] == "FinancialJuice"
    assert item["evidence_status"] == "unverified_headline"
    assert item["trade_authorized"] is False
    assert item["execution_status"] == "advisory_only"
    serialized = json.dumps(data)
    assert "private research narrative" not in serialized
    assert "classification=internal" not in serialized
    assert "sources" not in data["headlines"][0]
