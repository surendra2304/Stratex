import hashlib
import json
from stratex_agents.forward_mysql_persistence import ForwardMySQLMirror


class _Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, query, params=None):
        self.connection.statements.append((query, params))

    def executemany(self, query, rows):
        rows = list(rows)
        self.connection.statements.append((query, rows))
        self.rowcount = len(rows)
        if query.startswith("INSERT IGNORE"):
            self.connection.event_rows.extend(rows)


class _Connection:
    def __init__(self):
        self.statements = []
        self.event_rows = []
        self.committed = False
        self.closed = False

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def _configured(monkeypatch):
    for name, value in {
        "MYSQL_HOST": "127.0.0.1",
        "MYSQL_PORT": "13306",
        "MYSQL_STRATEX_USER": "stratex",
        "MYSQL_STRATEX_PASSWORD": "test-secret",
        "MYSQL_STRATEX_DB": "stratex_research",
    }.items():
        monkeypatch.setenv(name, value)
    return _Connection()


def test_unconfigured_database_is_disabled_without_fallback_dsn(monkeypatch):
    for name in (
        "MYSQL_HOST",
        "MYSQL_PORT",
        "MYSQL_STRATEX_USER",
        "MYSQL_STRATEX_PASSWORD",
        "MYSQL_STRATEX_DB",
    ):
        monkeypatch.delenv(name, raising=False)

    assert ForwardMySQLMirror.from_env() is None


def test_partial_database_configuration_fails_closed_without_secret_echo(monkeypatch):
    monkeypatch.setenv("MYSQL_HOST", "127.0.0.1")
    monkeypatch.setenv("MYSQL_STRATEX_PASSWORD", "must-not-appear")
    try:
        ForwardMySQLMirror.from_env()
    except ValueError as exc:
        message = str(exc)
    else:
        raise AssertionError("partial configuration must fail closed")

    assert "MYSQL_STRATEX_DB" in message
    assert "must-not-appear" not in message


def test_mirror_syncs_jsonl_and_state_idempotently(tmp_path, monkeypatch):
    connection = _configured(monkeypatch)
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text('{"trade_id":"fill-1","pnl":2.5}\n', encoding="utf-8")
    portfolio = tmp_path / "portfolio.json"
    portfolio.write_text('{"cash":1002.5}', encoding="utf-8")
    health = {"runner_status": "AVAILABLE"}

    mirror = ForwardMySQLMirror.from_env(connection_factory=lambda: connection)
    first = mirror.sync(
        ledger_path=ledger,
        portfolio_path=portfolio,
        health=health,
    )
    second = mirror.sync(
        ledger_path=ledger,
        portfolio_path=portfolio,
        health=health,
    )

    event_rows = [entry for entry in connection.event_rows]
    expected_id = hashlib.sha256(
        b"paper_trade_ledger\0"
        + b"0\0"
        + b"{\"pnl\":2.5,\"trade_id\":\"fill-1\"}"
    ).hexdigest()
    assert first["events_synced"] == 1
    assert second["events_synced"] == 0
    assert len(event_rows) == 1
    assert event_rows[0][0] == expected_id
    assert connection.committed is True
    assert connection.closed is True
    assert any("CREATE TABLE IF NOT EXISTS stratex_forward_events" in q for q, _ in connection.statements)
    assert any("ON DUPLICATE KEY UPDATE" in q for q, _ in connection.statements)


def test_failed_database_commit_does_not_advance_file_offset(tmp_path, monkeypatch):
    connection = _configured(monkeypatch)
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text('{"trade_id":"fill-1"}\n', encoding="utf-8")
    mirror = ForwardMySQLMirror.from_env(connection_factory=lambda: connection)

    def fail_commit():
        raise OSError("database unavailable")

    connection.commit = fail_commit
    for _ in range(2):
        try:
            mirror.sync(ledger_path=ledger, portfolio_path=None, health={})
        except OSError:
            pass
        else:
            raise AssertionError("failed commit must propagate")

    writes = [rows for query, rows in connection.statements if query.startswith("INSERT IGNORE")]
    assert len(writes) == 2
    assert writes[0] == writes[1]


def test_malformed_jsonl_is_not_marked_synced(tmp_path, monkeypatch):
    connection = _configured(monkeypatch)
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text('{not-json}\n', encoding="utf-8")
    mirror = ForwardMySQLMirror.from_env(connection_factory=lambda: connection)

    try:
        mirror.sync(ledger_path=ledger, portfolio_path=None, health={})
    except ValueError as exc:
        assert "ledger" in str(exc).lower()
    else:
        raise AssertionError("malformed local artifact must not be mirrored")


def test_forward_health_reports_heatwave_only_after_committed_sync(
    tmp_path, monkeypatch
):
    mirror_calls = []

    class Mirror:
        def sync(self, **kwargs):
            mirror_calls.append(kwargs)
            return {"events_synced": 1, "states_synced": 2}

    monkeypatch.setattr(
        ForwardMySQLMirror,
        "from_env",
        classmethod(lambda cls, **kwargs: Mirror()),
    )
    monkeypatch.chdir(tmp_path)
    import paper_forward_runner

    portfolio = tmp_path / "portfolio.json"
    portfolio.write_text('{"cash":1000}', encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text('{"trade_id":"fill-1"}\n', encoding="utf-8")
    signals = tmp_path / "signals.jsonl"
    signals.write_text("", encoding="utf-8")
    health = paper_forward_runner.ForwardHealth()

    assert health.refresh_local_storage_status(
        str(portfolio), str(ledger), str(signals)
    )
    assert health.persistence == "OK"
    assert health.cloud_persistence_status == "OK"
    assert health.storage_scope == "MYSQL_HEATWAVE_AND_HOST_LOCAL_RECOVERY"
    assert mirror_calls and mirror_calls[0]["ledger_path"] == str(ledger)


def test_forward_health_keeps_local_record_and_marks_database_unavailable(
    tmp_path, monkeypatch
):
    class Mirror:
        def sync(self, **_kwargs):
            raise TimeoutError("unavailable")

    monkeypatch.setattr(
        ForwardMySQLMirror,
        "from_env",
        classmethod(lambda cls, **kwargs: Mirror()),
    )
    monkeypatch.chdir(tmp_path)
    import paper_forward_runner

    portfolio = tmp_path / "portfolio.json"
    portfolio.write_text('{"cash":1000}', encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("", encoding="utf-8")
    signals = tmp_path / "signals.jsonl"
    signals.write_text("", encoding="utf-8")
    health = paper_forward_runner.ForwardHealth()

    assert health.refresh_local_storage_status(
        str(portfolio), str(ledger), str(signals)
    )
    assert health.persistence == "CLOUD_UNAVAILABLE"
    assert health.cloud_persistence_status == "UNAVAILABLE"
    assert health.local_write_status == "WRITABLE"
    assert json.loads((tmp_path / "forward_health.json").read_text())["persistence"] == "CLOUD_UNAVAILABLE"
