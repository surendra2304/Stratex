"""Tests for Stratex/scripts/snapshot_fill_ledger.py (TASK-STR-126 child A).

Hermetic: everything runs under tmp_path with a fake ledger; no fleet, no
network, no daemon. Run from the repo root:
    python3 -m pytest Stratex/tests/test_snapshot_fill_ledger.py -q
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "snapshot_fill_ledger.py"


def _run(*args: str, state_dir: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args, "--state-dir", str(state_dir)],
        capture_output=True,
        text=True,
        timeout=60,
    )


def _ledger_rows() -> list[dict]:
    return [
        {
            "strategy": "s1",
            "engine": "daemon",
            "venue": "binance_futures",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "qty": 0.01,
            "entry_price": 60000.0,
            "exit_price": 61000.0,
            "net_pnl": 10.0,
            "gross_pnl": 10.5,
            "fees": 0.5,
            "order_id": "111",
            "recorded_at": "2026-12-03T05:00:00.000000+00:00",
            "record_type": "FILL",
        },
        {
            "strategy": "s2",
            "engine": "daemon",
            "venue": "binance_futures",
            "symbol": "ETHUSDT",
            "side": "SHORT",
            "qty": 1.0,
            "entry_price": 3000.0,
            "exit_price": 2990.0,
            "net_pnl": -2.5,
            "gross_pnl": -2.0,
            "fees": 0.5,
            "order_id": "",  # placeholder: close not yet filled in
            "recorded_at": "2026-12-03T06:00:00.000000+00:00",
            "record_type": "FILL",
        },
    ]


@pytest.fixture()
def state_dir(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir()
    ledger = state / "fill_ledger.jsonl"
    ledger.write_text(
        "".join(json.dumps(r) + "\n" for r in _ledger_rows()), encoding="utf-8"
    )
    return state


def test_snapshot_then_verify_round_trip(state_dir: Path) -> None:
    snap = _run("snapshot", state_dir=state_dir)
    assert snap.returncode == 0, snap.stdout + snap.stderr
    assert "SNAPSHOT_OK" in snap.stdout
    assert "rows=2" in snap.stdout
    assert "net_pnl=7.5" in snap.stdout
    verify = _run("verify", state_dir=state_dir)
    assert verify.returncode == 0, verify.stdout + verify.stderr
    assert "VERIFY_OK" in verify.stdout
    assert "FAIL" not in verify.stdout
    manifest = json.loads(
        next((state_dir / "snapshots").glob("*/manifest.json")).read_text()
    )
    assert manifest["rows"] == 2
    assert manifest["net_pnl"] == 7.5
    assert manifest["placeholders_without_order_id"] == 1
    assert manifest["prev_chain_sha256"] == "GENESIS"


def test_second_snapshot_is_idempotent_when_ledger_unchanged(state_dir: Path) -> None:
    assert _run("snapshot", state_dir=state_dir).returncode == 0
    second = _run("snapshot", state_dir=state_dir)
    assert second.returncode == 0
    assert "ALREADY_SNAPSHOTTED" in second.stdout
    assert len(list((state_dir / "snapshots").glob("20*"))) == 1


def test_snapshot_files_are_read_only(state_dir: Path) -> None:
    _run("snapshot", state_dir=state_dir)
    snap_dir = next((state_dir / "snapshots").glob("20*"))
    import stat

    assert not (stat.S_IMODE((snap_dir / "fill_ledger.jsonl").stat().st_mode) & 0o200)
    assert not (stat.S_IMODE((snap_dir / "manifest.json").stat().st_mode) & 0o200)


def test_verify_detects_tampered_snapshot_copy(state_dir: Path, tmp_path: Path) -> None:
    _run("snapshot", state_dir=state_dir)
    snap_dir = next((state_dir / "snapshots").glob("20*"))
    copy = tmp_path / "tampered"
    copy.mkdir()
    (copy / "fill_ledger.jsonl").write_bytes(
        (snap_dir / "fill_ledger.jsonl").read_bytes() + b'{"tampered": true}\n'
    )
    (copy / "manifest.json").write_bytes((snap_dir / "manifest.json").read_bytes())
    verify = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "verify",
            "--state-dir",
            str(state_dir),
            "--snapshot-dir",
            str(copy),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert verify.returncode == 1
    assert "VERIFY_FAIL" in verify.stdout
    assert "FAIL ledger_sha256" in verify.stdout


def test_verify_detects_broken_chain(state_dir: Path) -> None:
    _run("snapshot", state_dir=state_dir)
    ledger = state_dir / "fill_ledger.jsonl"
    ledger.write_text(
        ledger.read_text(encoding="utf-8")
        + json.dumps({**_ledger_rows()[0], "order_id": "999", "net_pnl": 1.0})
        + "\n",
        encoding="utf-8",
    )
    _run("snapshot", state_dir=state_dir)
    chain_log = state_dir / "snapshots" / "MANIFEST.jsonl"
    lines = chain_log.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["net_pnl"] = 9999.0
    lines[0] = json.dumps(tampered, sort_keys=True)
    chain_log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    verify = _run("verify", state_dir=state_dir)
    assert verify.returncode == 1
    assert "VERIFY_FAIL" in verify.stdout
    assert "FAIL chain_link" in verify.stdout or "FAIL chain_intact_from_genesis" in verify.stdout


def test_canonical_hash_ignores_key_order_and_whitespace(state_dir: Path) -> None:
    _run("snapshot", state_dir=state_dir)
    first = json.loads(
        next((state_dir / "snapshots").glob("*/manifest.json")).read_text()
    )
    # Re-serialize the same rows with reversed key order and compact
    # separators (different whitespace, same content). Must stay one JSON
    # object per line: the ledger is JSONL, and indent=1 multi-line output
    # is not valid JSONL (it broke this test in PR CI, WATCH561 §5 fix).
    rows = _ledger_rows()
    reserialized = "".join(
        json.dumps(dict(reversed(list(r.items()))), separators=(",", ":"))
        + "\n"
        for r in rows
    )
    (state_dir / "fill_ledger.jsonl").write_text(reserialized, encoding="utf-8")
    # Bytes differ, so a new snapshot is taken — but the canonical content
    # hash must be identical: no real content change happened.
    second = _run("snapshot", state_dir=state_dir)
    assert "SNAPSHOT_OK" in second.stdout
    # Latest manifest by taken_at_utc, not snapshot_id: same-second
    # snapshots carry a microsecond suffix that sorts before the plain
    # second-precision id, so snapshot_id order is not chronological.
    manifests = sorted(
        (state_dir / "snapshots").glob("*/manifest.json"),
        key=lambda p: json.loads(p.read_text())["taken_at_utc"],
    )
    second_manifest = json.loads(manifests[-1].read_text())
    assert (
        second_manifest["canonical_content_sha256"]
        == first["canonical_content_sha256"]
    )
    # A real content change must produce a different canonical hash.
    rows[0]["net_pnl"] = 99.0
    (state_dir / "fill_ledger.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )
    third = _run("snapshot", state_dir=state_dir)
    assert "SNAPSHOT_OK" in third.stdout
    manifests = sorted(
        (state_dir / "snapshots").glob("*/manifest.json"),
        key=lambda p: json.loads(p.read_text())["taken_at_utc"],
    )
    third_manifest = json.loads(manifests[-1].read_text())
    assert (
        third_manifest["canonical_content_sha256"]
        != first["canonical_content_sha256"]
    )


def test_snapshot_refuses_missing_ledger(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    result = _run("snapshot", state_dir=empty)
    assert result.returncode == 1
    assert "ledger not found" in result.stderr
