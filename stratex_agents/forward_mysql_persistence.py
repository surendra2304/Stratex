"""Idempotent MySQL mirror for Stratex's paper-forward evidence files.

The runner keeps its local JSON/JSONL files as its immediate write-ahead
record. When the Stratex HeatWave credentials are configured, this module
mirrors appended events and the current portfolio/health snapshots into the
stratex_research schema. It never embeds credentials in logs or errors.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping


EVENTS_TABLE = "stratex_forward_events"
STATE_TABLE = "stratex_forward_state"
JSONL_FILES = (
    ("paper_trade_ledger", "ledger_path"),
    ("forward_signal_log", "signal_path"),
    ("paper_equity_curve", "equity_path"),
)


class ForwardMySQLMirror:
    """Mirror local paper-forward artifacts to MySQL with retry-safe offsets."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        user: str,
        password: str,
        database: str,
        connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.database = database
        self._connection_factory = connection_factory
        self._offsets: dict[str, tuple[int, int, int]] = {}

    @classmethod
    def from_env(
        cls,
        *,
        environ: Mapping[str, str] | None = None,
        connection_factory: Callable[[], Any] | None = None,
    ) -> "ForwardMySQLMirror | None":
        """Build from the credential names in CREDENTIALS.md; None means off."""
        env = os.environ if environ is None else environ
        names = (
            "MYSQL_HOST",
            "MYSQL_PORT",
            "MYSQL_STRATEX_USER",
            "MYSQL_STRATEX_PASSWORD",
            "MYSQL_STRATEX_DB",
        )
        values = {name: (env.get(name) or "").strip() for name in names}
        present = {name for name, value in values.items() if value}
        if not present:
            return None
        missing = [name for name in names if not values[name]]
        if missing:
            raise ValueError(
                "incomplete Stratex MySQL configuration; missing " + ", ".join(missing)
            )
        try:
            port = int(values["MYSQL_PORT"])
        except ValueError:
            raise ValueError("MYSQL_PORT must be an integer") from None
        if not 1 <= port <= 65535:
            raise ValueError("MYSQL_PORT is outside the valid TCP port range")
        return cls(
            host=values["MYSQL_HOST"],
            port=port,
            user=values["MYSQL_STRATEX_USER"],
            password=values["MYSQL_STRATEX_PASSWORD"],
            database=values["MYSQL_STRATEX_DB"],
            connection_factory=connection_factory,
        )

    def _connect(self):
        if self._connection_factory is not None:
            return self._connection_factory()
        import pymysql

        return pymysql.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            database=self.database,
            charset="utf8mb4",
            connect_timeout=4,
            read_timeout=8,
            write_timeout=8,
            autocommit=False,
        )

    def sync(
        self,
        *,
        ledger_path: str | Path | None,
        portfolio_path: str | Path | None,
        health: Mapping[str, Any],
        signal_path: str | Path | None = None,
        equity_path: str | Path | None = None,
    ) -> dict[str, int]:
        """Mirror complete appended JSONL records and current state atomically.

        File offsets advance only after the MySQL transaction commits. A process
        restart replays local records from byte zero; primary-key hashes make
        that replay idempotent.
        """
        connection = self._connect()
        pending_offsets: dict[str, tuple[int, int, int]] = {}
        events: list[tuple[str, str, str]] = []
        state_rows: list[tuple[str, str]] = []
        inserted = 0
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"CREATE TABLE IF NOT EXISTS {EVENTS_TABLE} ("
                    "event_id CHAR(64) NOT NULL PRIMARY KEY,"
                    "record_kind VARCHAR(48) NOT NULL,"
                    "payload_json JSON NOT NULL,"
                    "created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),"
                    "KEY ix_stratex_forward_kind_created (record_kind, created_at)"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
                )
                cursor.execute(
                    f"CREATE TABLE IF NOT EXISTS {STATE_TABLE} ("
                    "state_key VARCHAR(64) NOT NULL PRIMARY KEY,"
                    "payload_json JSON NOT NULL,"
                    "updated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) "
                    "ON UPDATE CURRENT_TIMESTAMP(6)"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
                )

                paths = {
                    "ledger_path": ledger_path,
                    "signal_path": signal_path,
                    "equity_path": equity_path,
                }
                for kind, path_key in JSONL_FILES:
                    path_value = paths[path_key]
                    if path_value is None:
                        continue
                    path = Path(path_value)
                    if not path.exists():
                        continue
                    identity = path.stat()
                    key = str(path.resolve())
                    old_dev, old_ino, offset = self._offsets.get(key, (0, 0, 0))
                    if (
                        identity.st_dev != old_dev
                        or identity.st_ino != old_ino
                        or identity.st_size < offset
                    ):
                        offset = 0
                    new_offset = offset
                    with path.open("rb") as source:
                        source.seek(offset)
                        while True:
                            start = source.tell()
                            raw = source.readline()
                            if not raw or not raw.endswith(b"\n"):
                                break
                            try:
                                record = json.loads(raw)
                            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                                raise ValueError(
                                    f"{kind} has malformed JSON at byte {start}"
                                ) from exc
                            if not isinstance(record, dict):
                                raise ValueError(
                                    f"{kind} has a non-object record at byte {start}"
                                )
                            payload = json.dumps(
                                record,
                                sort_keys=True,
                                separators=(",", ":"),
                                ensure_ascii=False,
                                allow_nan=False,
                            )
                            event_id = hashlib.sha256(
                                f"{kind}\0{start}\0".encode("utf-8")
                                + payload.encode("utf-8")
                            ).hexdigest()
                            events.append((event_id, kind, payload))
                            new_offset = source.tell()
                    pending_offsets[key] = (
                        identity.st_dev,
                        identity.st_ino,
                        new_offset,
                    )

                if events:
                    cursor.executemany(
                        f"INSERT IGNORE INTO {EVENTS_TABLE} "
                        "(event_id, record_kind, payload_json) VALUES (%s, %s, %s)",
                        events,
                    )
                    inserted = max(0, int(getattr(cursor, "rowcount", 0) or 0))

                if portfolio_path is not None:
                    portfolio_file = Path(portfolio_path)
                    if portfolio_file.exists():
                        portfolio = self._read_json_object(portfolio_file, "portfolio")
                        state_rows.append(("paper_portfolio", self._canonical(portfolio)))
                state_rows.append(("forward_health", self._canonical(dict(health))))
                cursor.executemany(
                    f"INSERT INTO {STATE_TABLE} (state_key, payload_json) VALUES (%s, %s) "
                    "ON DUPLICATE KEY UPDATE payload_json=VALUES(payload_json), "
                    "updated_at=CURRENT_TIMESTAMP(6)",
                    state_rows,
                )
            connection.commit()
            self._offsets.update(pending_offsets)
            return {"events_synced": inserted, "states_synced": len(state_rows)}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _read_json_object(path: Path, label: str) -> dict[str, Any]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"{label} snapshot is unreadable") from exc
        if not isinstance(value, dict):
            raise ValueError(f"{label} snapshot must be a JSON object")
        return value

    @staticmethod
    def _canonical(value: dict[str, Any]) -> str:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
