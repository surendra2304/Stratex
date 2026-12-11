#!/usr/bin/env python3
"""Immutable, hash-chained snapshots of the authoritative Stratex fill ledger.

TASK-STR-126 child A (single authoritative daemon + immutable snapshots).

Why this exists: on 2026-12-03 ~14:12 UTC the live ledger on Stratex-Server
was rewritten in place (5 placeholder rows backfilled with real order_ids and
net PnL; net +84.2908 -> +73.9427) with no snapshot, no hash record and no
audit trail beyond an incidental `.bak-` file. Until this tool, no Stratex
profit figure was provable against a fixed point in time. From now on every
ledger state gets a read-only, hash-chained snapshot *before* any rewrite, so
any later change is detectable and attributable.

Snapshot layout (under <state>/snapshots/):
    <UTC stamp>/fill_ledger.jsonl   byte copy of the ledger at snapshot time
    <UTC stamp>/manifest.json       hashes, counts, sums, daemon identity
    MANIFEST.jsonl                  append-only chain log; each entry carries
                                    prev_chain_sha256 = sha256 of the previous
                                    manifest line (GENESIS for the first).

Integrity model:
  * ledger_sha256 covers the exact file bytes; canonical_content_sha256 covers
    the rows as canonical JSON (sorted keys, sorted by order_id/recorded_at/
    symbol), so a whitespace-only re-serialization does not false-alarm while
    any real content change is caught.
  * Snapshot files and dirs are chmod 444/555 after writing; the chain log
    makes silent edits to earlier entries detectable (verify recomputes every
    prev_chain link from GENESIS).
  * The tool never writes to the ledger itself, never restarts a service and
    never touches the network. It only reads state and writes snapshots.

Usage (on Stratex-Server, from the repo checkout):
    python3 Stratex/scripts/snapshot_fill_ledger.py snapshot [--state-dir DIR]
    python3 Stratex/scripts/snapshot_fill_ledger.py verify [--state-dir DIR]
        [--snapshot-id STAMP]
    python3 Stratex/scripts/snapshot_fill_ledger.py verify --state-dir DIR \
        --snapshot-dir /path/to/snapshot   # verify a copy elsewhere

Exit codes: 0 ok / already snapshotted, 1 verification mismatch or error,
2 usage error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

TOOL_VERSION = "1.0.0"
LEDGER_NAME = "fill_ledger.jsonl"
SNAPSHOT_ROOT_NAME = "snapshots"
CHAIN_LOG_NAME = "MANIFEST.jsonl"
GENESIS = "GENESIS"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _md5_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _canonical_content_sha256(rows: list[dict]) -> str:
    """Hash of the rows as canonical JSON, independent of key order,
    whitespace and file row order."""
    h = hashlib.sha256()
    keyed = sorted(
        rows,
        key=lambda r: (
            str(r.get("order_id", "")),
            str(r.get("recorded_at", "")),
            str(r.get("symbol", "")),
        ),
    )
    for row in keyed:
        h.update(
            json.dumps(row, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
    return h.hexdigest()


def _load_rows(path: Path) -> list[dict]:
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _summarize(rows: list[dict]) -> dict:
    net = round(sum(float(r.get("net_pnl", 0) or 0) for r in rows), 4)
    gross = round(sum(float(r.get("gross_pnl", 0) or 0) for r in rows), 4)
    fees = round(sum(float(r.get("fees", 0) or 0) for r in rows), 4)
    recorded = [str(r.get("recorded_at", "")) for r in rows if r.get("recorded_at")]
    placeholders = sum(1 for r in rows if not str(r.get("order_id", "")).strip())
    return {
        "rows": len(rows),
        "net_pnl": net,
        "gross_pnl": gross,
        "fees": fees,
        "placeholders_without_order_id": placeholders,
        "first_recorded_at": min(recorded) if recorded else None,
        "last_recorded_at": max(recorded) if recorded else None,
    }


def _daemon_info() -> dict:
    """Identify the single authoritative daemon process (run_daemon.py)."""
    info: dict = {"pid": None, "cmdline": None, "count": 0}
    try:
        out = subprocess.run(
            ["pgrep", "-af", "run_daemon"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout.strip()
        # pgrep -af also matches our own shell wrapper; filter to the real
        # daemon invocation (python -u .../run_daemon.py).
        pids = []
        for line in out.splitlines():
            if "run_daemon.py" in line and "pgrep" not in line:
                pid = line.split()[0]
                if pid.isdigit():
                    pids.append((int(pid), line.strip()))
        info["count"] = len(pids)
        if pids:
            info["pid"] = pids[0][0]
            info["cmdline"] = pids[0][1]
    except Exception:  # noqa: BLE001 - best effort; snapshot must not fail
        pass
    return info


def _default_state_dir() -> Path:
    env = os.environ.get("STRATEX_STATE_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "state"


def _chain_prev_sha(chain_log: Path) -> str:
    """sha256 of the last line of the chain log, or GENESIS if empty."""
    if not chain_log.exists():
        return GENESIS
    last = None
    with open(chain_log, "rb") as fh:
        for line in fh:
            if line.strip():
                last = line
    if last is None:
        return GENESIS
    return hashlib.sha256(last.rstrip(b"\n")).hexdigest()


def _stable_copy(src: Path, dst: Path, attempts: int = 3) -> None:
    """Copy src to dst; retry if the live ledger changed mid-copy."""
    for attempt in range(attempts):
        before = src.stat()
        data = src.read_bytes()
        after = src.stat()
        if (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size):
            dst.write_bytes(data)
            return
        if attempt == attempts - 1:
            raise RuntimeError(
                f"ledger changed during copy {attempts} times; refusing snapshot"
            )
        time.sleep(0.5)


def _read_chain(chain_log: Path) -> list[dict]:
    entries = []
    if chain_log.exists():
        with open(chain_log, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    entries.append(json.loads(line))
    return entries


def cmd_snapshot(state_dir: Path) -> int:
    ledger = state_dir / LEDGER_NAME
    if not ledger.exists():
        print(f"ERROR: ledger not found: {ledger}", file=sys.stderr)
        return 1
    root = state_dir / SNAPSHOT_ROOT_NAME
    root.mkdir(parents=True, exist_ok=True)
    chain_log = root / CHAIN_LOG_NAME

    ledger_sha = _sha256_file(ledger)
    ledger_md5 = _md5_file(ledger)
    entries = _read_chain(chain_log)
    if entries and entries[-1].get("ledger_sha256") == ledger_sha:
        print(
            f"ALREADY_SNAPSHOTTED snapshot_id={entries[-1]['snapshot_id']} "
            f"ledger_sha256={ledger_sha}"
        )
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snap_dir = root / stamp
    if snap_dir.exists():  # same-second rerun: disambiguate, never overwrite
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        snap_dir = root / stamp
    snap_dir.mkdir(parents=True)

    snap_ledger = snap_dir / LEDGER_NAME
    _stable_copy(ledger, snap_ledger)
    # Hash the copy we actually stored, not the (possibly moved) live file.
    snap_sha = _sha256_file(snap_ledger)
    snap_md5 = _md5_file(snap_ledger)
    rows = _load_rows(snap_ledger)
    summary = _summarize(rows)
    daemon = _daemon_info()

    manifest = {
        "tool": "snapshot_fill_ledger.py",
        "tool_version": TOOL_VERSION,
        "task": "TASK-STR-126 child A",
        "snapshot_id": stamp,
        "taken_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "host": os.uname().nodename,
        "ledger": LEDGER_NAME,
        "ledger_md5": snap_md5,
        "ledger_sha256": snap_sha,
        "canonical_content_sha256": _canonical_content_sha256(rows),
        "daemon": daemon,
        "prev_chain_sha256": _chain_prev_sha(chain_log),
        **summary,
    }
    manifest_path = snap_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    chain_entry = {
        "snapshot_id": stamp,
        "ledger_sha256": snap_sha,
        "canonical_content_sha256": manifest["canonical_content_sha256"],
        "rows": summary["rows"],
        "net_pnl": summary["net_pnl"],
        "prev_chain_sha256": manifest["prev_chain_sha256"],
    }
    with open(chain_log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(chain_entry, sort_keys=True) + "\n")

    # Immutable: read-only snapshot files and dirs (owner-write removed).
    snap_ledger.chmod(0o444)
    manifest_path.chmod(0o444)
    snap_dir.chmod(0o555)
    print(
        f"SNAPSHOT_OK snapshot_id={stamp} rows={summary['rows']} "
        f"net_pnl={summary['net_pnl']} ledger_sha256={snap_sha} "
        f"daemon_pid={daemon['pid']} daemon_count={daemon['count']}"
    )
    return 0


def _verify_snapshot_dir(snap_dir: Path, chain_log: Path | None) -> tuple[bool, list[str]]:
    checks: list[str] = []
    ok = True

    def check(name: str, passed: bool, detail: str = "") -> None:
        nonlocal ok
        checks.append(f"{'PASS' if passed else 'FAIL'} {name} {detail}".rstrip())
        if not passed:
            ok = False

    manifest_path = snap_dir / "manifest.json"
    ledger_path = snap_dir / LEDGER_NAME
    if not manifest_path.exists() or not ledger_path.exists():
        return False, ["FAIL snapshot files missing in " + str(snap_dir)]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    rows = _load_rows(ledger_path)
    summary = _summarize(rows)
    check("ledger_sha256", _sha256_file(ledger_path) == manifest["ledger_sha256"])
    check("ledger_md5", _md5_file(ledger_path) == manifest["ledger_md5"])
    check(
        "canonical_content_sha256",
        _canonical_content_sha256(rows) == manifest["canonical_content_sha256"],
    )
    check("rows", summary["rows"] == manifest["rows"], f"({summary['rows']})")
    check("net_pnl", summary["net_pnl"] == manifest["net_pnl"], f"({summary['net_pnl']})")
    check(
        "placeholders",
        summary["placeholders_without_order_id"]
        == manifest["placeholders_without_order_id"],
        f"({summary['placeholders_without_order_id']})",
    )
    # Read-only enforcement: snapshot files must not be owner-writable.
    mode = stat.S_IMODE(ledger_path.stat().st_mode)
    check("ledger_readonly", not (mode & stat.S_IWUSR), f"(mode {oct(mode)})")
    mode_m = stat.S_IMODE(manifest_path.stat().st_mode)
    check("manifest_readonly", not (mode_m & stat.S_IWUSR), f"(mode {oct(mode_m)})")

    if chain_log is not None and chain_log.exists():
        entries = _read_chain(chain_log)
        wanted = manifest["snapshot_id"]
        idx = next(
            (i for i, e in enumerate(entries) if e.get("snapshot_id") == wanted), None
        )
        check("chain_entry_present", idx is not None)
        if idx is not None:
            entry = entries[idx]
            check("chain_ledger_sha256", entry.get("ledger_sha256") == manifest["ledger_sha256"])
            check(
                "chain_canonical_sha256",
                entry.get("canonical_content_sha256")
                == manifest["canonical_content_sha256"],
            )
            prev = GENESIS
            if idx > 0:
                prev_line = json.dumps(entries[idx - 1], sort_keys=True)
                prev = hashlib.sha256(prev_line.encode("utf-8")).hexdigest()
            check("chain_link", entry.get("prev_chain_sha256") == prev)
            # Full chain integrity from GENESIS to this entry.
            chain_ok = True
            expect = GENESIS
            for e in entries[: idx + 1]:
                if e.get("prev_chain_sha256") != expect:
                    chain_ok = False
                    break
                expect = hashlib.sha256(
                    json.dumps(e, sort_keys=True).encode("utf-8")
                ).hexdigest()
            check("chain_intact_from_genesis", chain_ok)
    return ok, checks


def cmd_verify(state_dir: Path, snapshot_id: str | None, snapshot_dir: Path | None) -> int:
    root = state_dir / SNAPSHOT_ROOT_NAME
    chain_log = root / CHAIN_LOG_NAME
    if snapshot_dir is not None:
        snap_dir = snapshot_dir
        log = chain_log if chain_log.exists() else None
    else:
        if snapshot_id is None:
            entries = _read_chain(chain_log)
            if not entries:
                print("ERROR: no snapshots in chain log", file=sys.stderr)
                return 1
            snapshot_id = entries[-1]["snapshot_id"]
        snap_dir = root / snapshot_id
        log = chain_log
    ok, checks = _verify_snapshot_dir(snap_dir, log)
    for line in checks:
        print(line)
    print(f"VERIFY_{'OK' if ok else 'FAIL'} snapshot_id={snap_dir.name}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_snap = sub.add_parser("snapshot", help="take an immutable ledger snapshot")
    p_snap.add_argument("--state-dir", type=Path, default=None)
    p_ver = sub.add_parser("verify", help="verify a snapshot and the chain")
    p_ver.add_argument("--state-dir", type=Path, default=None)
    p_ver.add_argument("--snapshot-id", default=None)
    p_ver.add_argument("--snapshot-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    state_dir = args.state_dir or _default_state_dir()
    if args.command == "snapshot":
        return cmd_snapshot(state_dir)
    return cmd_verify(state_dir, args.snapshot_id, args.snapshot_dir)


if __name__ == "__main__":
    sys.exit(main())
