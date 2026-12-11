"""TASK-STR-JUDGING-REVISIT — the daemon-activity probe, not the cap,
starves the self-experiment loop; a 60s poll catches the idle windows.

Live proof (Stratex-Server, 2026-11-30): the loop IS alive and the
G7 logging fix IS working — bot.log carries
"self-experiment cycle skipped: work_in_progress" at 00:20, 00:35,
00:50 UTC, every 15 min, with load1 0.69-0.75 (the 1.4 load gate
OPEN) and the daily cap at 0/4. The skip reason is always
work_in_progress: the daemon-activity probe (loop.py: work_probe =
_not_ _scan_in_progress) returns False at every poll, because the
daemon's scan (~31-33s, measured from bot.log.1 evaluation bursts)
overruns its 15s scan interval, so the daemon is mid-scan ~92% of
the time and the probe is True only in the ~1-6s idle windows
between scans. A 15-minute poll samples that probe once per poll
and almost never lands in an idle window — 0 trials on Nov 30 UTC
— while the Nov 29 trials (00:12, 00:57, 02:12, 05:12 UTC) were
the rare polls that happened to land in one. The original judging
diagnosis ("the counter is at the daily cap, the loop is healthy")
was wrong: the cap explained Nov 29's 4/4, not Nov 30's 0/4.

The fix (bounds.py): DEFAULT_POLL_SECONDS 900 -> 60. A 60s poll
samples the probe ~15x more often and catches an idle window
within ~12 min (expected), so trials run on the days the load gate
opens. The daily cap (4) still bounds the trials; the judgement
bars, the load gate, and the breaker are unchanged.

These tests pin the fix: the poll interval, the daemon thread's
default poll, and the loop recovering from repeated
work_in_progress skips as soon as the probe opens.
"""

from __future__ import annotations

import inspect
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
)

from self_experiments import bounds
from self_experiments.counter import SEED_VALUE
from self_experiments.ledger import ExperimentLedger
from self_experiments.loop import SelfExperimentLoop
from self_experiments.store import StreamStore

FIXTURE_STORE = (
    Path(__file__).parent / "fixtures" / "selfexp_stream_store"
)

UTC_LOAD = 0.5  # well below the 1.4 gate on a 2-CPU box


class RecordingWriter:
    """A lesson writer that records deliveries instead of sending."""

    def __init__(self, succeed: bool = True):
        self.calls: list[tuple[str, dict, bool]] = []
        self.succeed = succeed

    def deliver(self, content, metadata, *, universal):
        self.calls.append((content, metadata, universal))
        return self.succeed


def make_loop(tmp_path, **kwargs):
    kwargs.setdefault("work_probe", lambda: True)
    return SelfExperimentLoop(
        store=StreamStore(FIXTURE_STORE),
        data_dir=tmp_path / "loop_data",
        lesson_writer=RecordingWriter(),
        **kwargs,
    )


def set_load(monkeypatch, load1, cpus=2, load5=None):
    """Pin the load the loop sees: load1 (and load5, defaulting to
    load1) with a 2-CPU box, matching production (gate 1.4)."""
    load5 = load1 if load5 is None else load5
    monkeypatch.setattr(
        os, "getloadavg", lambda: (load1, load5, load5)
    )
    monkeypatch.setattr(os, "cpu_count", lambda: cpus)


@pytest.fixture(autouse=True)
def _switch_on(monkeypatch):
    monkeypatch.setenv("STRATEX_SELF_EXPERIMENTS", "on")


class FlakyProbe:
    """A daemon-activity probe that is True only every Nth call —
    the production pattern: the daemon is mid-scan ~92% of the
    time, so the probe opens only in the brief idle windows."""

    def __init__(self, every_nth: int):
        self.every_nth = every_nth
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        return self.calls % self.every_nth == 0


# ---------------------------------------------------------------------------
# The poll interval
# ---------------------------------------------------------------------------


def test_poll_interval_is_60_seconds():
    # The revisit fix: 900s (15 min) almost never catches the probe
    # open (see module docstring); 60s catches an idle window within
    # ~12 min (expected). If this is ever raised again, the loop
    # starves again — the probe is True only ~8% of the time.
    assert bounds.DEFAULT_POLL_SECONDS == 60.0


def test_run_forever_default_poll_is_60_seconds():
    # run_forever is what the daemon thread runs (daemon_wiring
    # starts it with the default poll); the fix must reach the
    # live thread, not just the constant.
    default = inspect.signature(
        SelfExperimentLoop.run_forever
    ).parameters["poll_seconds"].default
    assert default == 60.0


# ---------------------------------------------------------------------------
# The loop recovers as soon as the probe opens
# ---------------------------------------------------------------------------


def test_loop_recovers_when_probe_opens(tmp_path, monkeypatch):
    # Production pattern, deterministic: the probe is False for 11
    # polls (daemon mid-scan) then True (an idle window). The load
    # gate is open and the cap is empty, so the only thing between
    # the loop and a trial is the probe.
    set_load(monkeypatch, UTC_LOAD)
    probe = FlakyProbe(every_nth=12)
    loop = make_loop(tmp_path, work_probe=probe)
    assert loop.counter.value == SEED_VALUE == 3979

    reports = [loop.run_one_cycle() for _ in range(12)]
    for report in reports[:11]:
        assert report.status == "skipped"
        assert report.reason == "work_in_progress"
    assert reports[11].status == "ran"
    assert reports[11].via == "load_gate"
    assert reports[11].n_global == 3980
    assert loop.counter.value == 3980


def test_frequent_polling_catches_rare_idle_window(tmp_path, monkeypatch):
    # The production probe opens only ~8% of the time (True every
    # 12th poll). Polling once per 15 min, a day of polls can miss
    # every window (0 trials on Nov 30 UTC). Polling every minute,
    # the loop catches a window within a dozen polls — this test
    # drives the loop through 20 polls and requires a trial.
    set_load(monkeypatch, UTC_LOAD)
    probe = FlakyProbe(every_nth=12)
    loop = make_loop(tmp_path, work_probe=probe)

    ran_at = None
    for i in range(20):
        report = loop.run_one_cycle()
        if report.status == "ran":
            ran_at = i
            break
        assert report.status == "skipped"
        assert report.reason == "work_in_progress"
    assert ran_at is not None, "no trial ran in 20 polls"
    assert ran_at == 11  # probe opens on its 12th call
    assert loop.counter.value == 3980
