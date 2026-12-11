# Stratex paper-forward persistence

The paper-forward runner keeps its existing local JSON and JSONL files as its
immediate write-ahead record. When the Stratex MySQL credentials are present,
it also mirrors the trade ledger, signal log, equity curve, portfolio snapshot,
and runner health into the `stratex_research` HeatWave database:

- `stratex_forward_events` stores append-only ledger, signal, and equity
  records. A SHA-256 key derived from the record kind, file byte offset, and
  canonical JSON makes retries and process restarts idempotent without
  collapsing identical records at different offsets.
- `stratex_forward_state` stores the latest portfolio and health snapshots.

The runner advances a local file offset only after the database transaction
commits. If the database is unavailable, it retains the local files, retries
after a short backoff, and reports `cloud_persistence_status=UNAVAILABLE`.
An absent or incomplete MySQL configuration is reported separately. The
forward experiment remains PAPER-only; persistence does not change its
30-day and 30-closed-trade validation gates.

## Connection path

The HeatWave endpoint is on the Oracle private network and is reachable from
Oracle Server 2. A systemd SSH reverse tunnel on Oracle Server 2 forwards it to
`127.0.0.1:13306` on Stratex-Server. The remote listener binds to loopback
only. Do not open MySQL to the public network.

Configure the Stratex service environment from Oracle Server 2's
`/opt/friday_universe/CREDENTIALS.md` values:

- `MYSQL_HOST=127.0.0.1`
- `MYSQL_PORT=13306`
- `MYSQL_STRATEX_USER`
- `MYSQL_STRATEX_PASSWORD`
- `MYSQL_STRATEX_DB`

Credential values belong in the Stratex service environment file and never in
the repository. The deploy workflow installs the exact PyMySQL pin from
`Stratex/requirements.lock` before restarting Stratex.service.
