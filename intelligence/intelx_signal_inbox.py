"""Durable, advisory-only intake for IntelX market research notices."""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from atomic_io import StateFileError, atomic_write_json, load_json_state, locked_path

MAX_BODY_BYTES = 64 * 1024
MAX_EVENTS = 5000
DEFAULT_PATH = Path(__file__).resolve().parents[1] / "data" / "intelx_signal_inbox.json"
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_DOMAIN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class IntelXSignalValidationError(ValueError):
    """An IntelX notice is malformed or exceeds its bounded contract."""


class IntelXSignalConflictError(IntelXSignalValidationError):
    """A previously used run id arrived with a different payload."""


def _short_text(value: Any, field: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str):
        raise IntelXSignalValidationError(f"{field} must be text")
    clean = "".join(ch for ch in value if ch >= " " and ch != "\x7f").strip()
    if required and not clean:
        raise IntelXSignalValidationError(f"{field} is required")
    if len(clean) > limit:
        raise IntelXSignalValidationError(f"{field} exceeds {limit} characters")
    return clean


def _normalize_sources(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 20:
        raise IntelXSignalValidationError("research_intel.sources must be a list of at most 20 items")
    sources: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise IntelXSignalValidationError("each source must be an object")
        title = _short_text(item.get("title", ""), "source.title", 500)
        url = _short_text(item.get("url", ""), "source.url", 2048)
        parsed = urlsplit(url)
        if url and (parsed.scheme not in {"http", "https"} or not parsed.netloc):
            raise IntelXSignalValidationError("source.url must be an absolute HTTP(S) URL")
        sources.append({"title": title, "url": url})
    return sources


def normalize_intelx_signal(body: Any) -> dict[str, Any]:
    """Keep only the bounded advisory fields Stratex needs; never accept orders."""
    if not isinstance(body, dict) or body.get("event") != "research_trade_signal":
        raise IntelXSignalValidationError("event must be research_trade_signal")
    data = body.get("data")
    if not isinstance(data, dict):
        raise IntelXSignalValidationError("data must be an object")
    run_id = _short_text(data.get("run_id"), "run_id", 128, required=True)
    if not _ID_RE.fullmatch(run_id):
        raise IntelXSignalValidationError("run_id contains unsupported characters")
    summary = _short_text(data.get("finding_summary"), "finding_summary", 2000, required=True)
    category = _short_text(data.get("category", "general_research_intel"), "category", 64)
    domain = _short_text(data.get("domain", "general"), "domain", 64)
    if category and not _DOMAIN_RE.fullmatch(category):
        raise IntelXSignalValidationError("category contains unsupported characters")
    if domain and not _DOMAIN_RE.fullmatch(domain):
        raise IntelXSignalValidationError("domain contains unsupported characters")
    confidence = data.get("confidence", 0.0)
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not math.isfinite(float(confidence)):
        raise IntelXSignalValidationError("confidence must be a finite number from 0 to 1")
    if not 0.0 <= float(confidence) <= 1.0:
        raise IntelXSignalValidationError("confidence must be from 0 to 1")
    suggested_assets = data.get("suggested_assets", [])
    if not isinstance(suggested_assets, list) or len(suggested_assets) > 20:
        raise IntelXSignalValidationError("suggested_assets must be a list of at most 20 items")
    assets = [_short_text(item, "suggested_asset", 32) for item in suggested_assets]
    raw_intel = data.get("research_intel")
    if raw_intel is not None and not isinstance(raw_intel, dict):
        raise IntelXSignalValidationError("research_intel must be an object")
    raw_intel = raw_intel or {}
    headline = raw_intel.get("headline")
    if headline is not None and not isinstance(headline, dict):
        raise IntelXSignalValidationError("research_intel.headline must be an object")
    headline_summary = None
    if headline is not None:
        impact = headline.get("impact") if isinstance(headline.get("impact"), dict) else {}
        headline_source = _normalize_sources([{
            "title": headline.get("source_name", ""),
            "url": headline.get("url", ""),
        }])[0]
        impact_score = impact.get("score")
        if isinstance(impact_score, bool) or not isinstance(impact_score, int) or not 0 <= impact_score <= 100:
            impact_score = None
        headline_summary = {
            "source_id": _short_text(headline.get("source_id", ""), "headline.source_id", 80),
            "source_name": headline_source["title"],
            "title": _short_text(headline.get("title", ""), "headline.title", 1000),
            "url": headline_source["url"],
            "published_at": _short_text(headline.get("published_at", ""), "headline.published_at", 80),
            "impact": {
                "score": impact_score,
                "tier": _short_text(impact.get("tier", ""), "headline.impact.tier", 32),
                "assets": [
                    _short_text(value, "headline.impact.asset", 32)
                    for value in impact.get("assets", [])[:20]
                    if isinstance(value, str)
                ] if isinstance(impact.get("assets", []), list) else [],
                "direction": _short_text(impact.get("direction", ""), "headline.impact.direction", 32),
            },
        }
    normalized = {
        "run_id": run_id,
        "finding_summary": summary,
        "category": category or "general_research_intel",
        "domain": domain or "general",
        "confidence": float(confidence),
        "suggested_assets": assets,
        "timestamp": _short_text(data.get("timestamp", ""), "timestamp", 80),
        "evidence_status": "unverified_headline" if headline_summary else "research_notice",
        "sources": _normalize_sources(raw_intel.get("sources")),
        "headline": headline_summary,
        "trade_authorized": False,
        "execution_status": "advisory_only",
    }
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(encoded) > MAX_BODY_BYTES:
        raise IntelXSignalValidationError("normalized notice exceeds the 64 KiB limit")
    normalized["payload_sha256"] = hashlib.sha256(encoded).hexdigest()
    return normalized


class IntelXSignalInbox:
    """Thread/process-safe append-only inbox with idempotent run ids."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or DEFAULT_PATH)

    def add(self, body: Any) -> tuple[str, dict[str, Any]]:
        event = normalize_intelx_signal(body)
        with locked_path(self.path):
            loaded = load_json_state(
                self.path,
                expected_type=dict,
                default_factory=lambda: {"schema_version": 1, "events": []},
            )
            if loaded.status == "corrupt":
                raise StateFileError("IntelX signal inbox is corrupt; preserved for operator recovery")
            state = loaded.data
            if state.get("schema_version") != 1 or not isinstance(state.get("events"), list):
                raise StateFileError("IntelX signal inbox has an unsupported schema")
            for existing in state["events"]:
                if existing.get("run_id") == event["run_id"]:
                    if existing.get("payload_sha256") != event["payload_sha256"]:
                        raise IntelXSignalConflictError("run_id was already used with a different payload")
                    return "duplicate", existing
            events = [*state["events"], event][-MAX_EVENTS:]
            atomic_write_json(self.path, {"schema_version": 1, "events": events})
        return "accepted", event

    def latest(self, limit: int = 20) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        with locked_path(self.path):
            loaded = load_json_state(
                self.path,
                expected_type=dict,
                default_factory=lambda: {"schema_version": 1, "events": []},
                quarantine=False,
            )
            if loaded.status == "missing":
                return []
            if loaded.status != "ok" or loaded.data.get("schema_version") != 1:
                raise StateFileError("IntelX signal inbox is unreadable or has an unsupported schema")
            events = loaded.data.get("events")
            if not isinstance(events, list):
                raise StateFileError("IntelX signal inbox has invalid event data")
            return list(reversed(events[-limit:]))


_default_inbox: IntelXSignalInbox | None = None


def get_intelx_signal_inbox() -> IntelXSignalInbox:
    global _default_inbox
    if _default_inbox is None:
        import os

        _default_inbox = IntelXSignalInbox(os.getenv("STRATEX_INTELX_SIGNAL_INBOX_FILE") or None)
    return _default_inbox
