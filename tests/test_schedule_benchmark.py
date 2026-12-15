"""Check the load fixture with fixed scheduler time, without latency thresholds."""

import sqlite3
from contextlib import closing
from pathlib import Path
from runpy import run_path
from time import time

import pytest

from nontainer_studio.app_schedules import LIVE_MIN_INTERVAL
from nontainer_studio.sessions import Registry


@pytest.fixture(scope="module")
def workload():
    return run_path(str(Path(__file__).parents[1] / "benchmarks/app_schedules.py"))


@pytest.mark.parametrize("case", ["baseline", "default", "aligned", "split"])
def test_workload_uses_the_real_published_clock(tmp_path, workload, case):
    with closing(Registry(store=tmp_path, model_factory=lambda *a: None)) as reg:
        reg._build_agent = lambda *a, **kw: None
        host = reg.app_schedules
        assert host.registry.min_interval == LIVE_MIN_INTERVAL == 60
        databases, _ = workload["setup"](reg, case, 1)
        assert len(databases) == (2 if case == "split" else 1)
        now = time()
        assert not host.tick(now)
        views = [host.registry.snapshot(dep) for dep in host.desired]
        assert set().union(*(v.errors for v in views)) == (
            {"fast-00"} if case == "default" else set()
        )
        runs = host.tick(now + 10)
        host.clock.drain()
        runs += host.tick(now + 60)
        host.clock.drain()
        result = workload["report"](databases, runs)
        fast = case in ("aligned", "split")
        assert result["commits"] == (
            {"minute": 1, "fast-00": 2} if fast else {"minute": 1}
        )
        assert result["coalesced"] == (4 if fast else 0)
        assert result["minute_start_lag"] == {
            "n": 1,
            "p50_ms": 0,
            "p95_ms": 0,
            "max_ms": 0,
        }
        assert (
            result["duplicate_slots"]
            == result["uncommitted"]
            == result["unexpected"]
            == 0
        )


def test_visitor_quantiles_use_nearest_rank(workload):
    assert workload["distribution"]([]) == {"n": 0}
    assert workload["distribution"]([i / 1000 for i in range(20, 0, -1)]) == {
        "n": 20,
        "p50_ms": 10,
        "p95_ms": 19,
        "max_ms": 20,
    }


def test_report_distinguishes_duplicate_and_missing_writes(workload):
    from types import SimpleNamespace

    class Audit:
        def query(self, _):
            return [("minute", "2030-01-01T00:00:00+00:00", "other", 1893456000)] * 2

    run = SimpleNamespace(id="minute", due=0, started=1, fire="lost", coalesced=3)
    stats = workload["report"]([Audit()], [run])
    assert stats["duplicate_slots"] == stats["unexpected"] == stats["uncommitted"] == 1
    assert stats["coalesced"] == 3
    assert stats["minute_write_lag"]["max_ms"] == 0
    outside = workload["report"]([Audit()], [run], end=-1)
    assert outside["after_window"] == 1
    assert outside["commits"] == {} and outside["minute_start_lag"] == {"n": 0}


def test_retention_fixture_checks_every_slot_without_replay(workload):
    minute, fast = (workload["retention"](1, step, repeats=1) for step in (60, 10))
    assert minute["retained_slots"] == 1440
    assert fast["retained_slots"] == 8640
    # Equal history caps and compact runs. Six times as many occurrences
    # should not materially increase the deployment payload.
    assert fast["state_bytes"] < 1.1 * minute["state_bytes"]


@pytest.mark.parametrize("case", ["aligned", "split"])
def test_minute_and_every_fast_job_progress_under_continuous_load(
    tmp_path, workload, case
):
    # Every poll lands on a fresh set of due times. An implementation
    # that restarts at the first two entries would starve the rest forever.
    with closing(Registry(store=tmp_path, model_factory=lambda *a: None)) as reg:
        reg._build_agent = lambda *a, **kw: None
        host = reg.app_schedules
        databases, _ = workload["setup"](reg, case, 4)
        start = int(time()) + 1.125
        assert not host.tick(start)
        views = [host.registry.snapshot(dep) for dep in host.desired]
        assert sum(not v.discovery_error for v in views) == min(2, len(views))
        for _ in range(len(views) - 1):
            assert not host.tick(start)
        runs = []
        for step in range(1, 5):
            batch = host.tick(start + step * 60)
            host.clock.drain()
            assert len(batch) == 2
            assert "minute" in {run.id for run in batch}
            assert all(run.due == start + step * 60 for run in batch)
            runs.extend(batch)
        result = workload["report"](databases, runs)
        assert result["commits"] == {
            "minute": 4,
            **{f"fast-{i:02}": 1 for i in range(4)},
        }
        assert (
            result["uncommitted"]
            == result["duplicate_slots"]
            == result["unexpected"]
            == 0
        )


def test_one_fast_interval_limit_leaves_minute_and_controls_available(
    tmp_path, workload
):
    with closing(Registry(store=tmp_path, model_factory=lambda *a: None)) as reg:
        reg._build_agent = lambda *a, **kw: None
        host = reg.app_schedules
        assert host.registry.min_interval == 60
        workload["setup"](reg, "limited", 4)
        (token,) = reg._manifest()["apps"]
        start = int(time()) + 1
        assert not host.tick(start)
        status = reg.app_schedule_status(token)
        assert not status["discovery_error"]
        assert [row["id"] for row in status["schedules"] if row["error"]] == [
            "fast-01",
            "fast-02",
            "fast-03",
        ]
        assert {r.id for r in host.tick(start + 60)} == {"minute", "fast-00"}
        host.clock.drain()
        reg.app_schedule_status(token, "pause", "fast-00")
        assert [r.id for r in host.tick(start + 120)] == ["minute"]
        host.clock.drain()
        assert not reg.app_schedule_status(token, "disable")["enabled"]


def test_busy_writer_and_failed_discovery_recover_without_replay(tmp_path, workload):
    with closing(Registry(store=tmp_path, model_factory=lambda *a: None)) as reg:
        reg._build_agent = lambda *a, **kw: None
        host = reg.app_schedules
        host.registry.min_interval = 10
        publish = workload["publish"]
        busy, _ = publish(reg, "busy", {"busy": "10s"})
        recovering, _ = publish(reg, "recover", {"recover": "10s"}, require_ready=True)
        now = time()
        assert not host.tick(now)
        deps = {e["session"]: e["deployment"] for e in reg._manifest()["apps"].values()}
        assert host.registry.snapshot(deps["recover"]).discovery_error
        with closing(sqlite3.connect(busy._path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            runs = host.tick(now + 10)
            host.clock.drain()
            assert [r.id for r in runs] == ["busy"]
            assert host.registry.snapshot(deps["busy"]).stats["busy"].failures == 1
        recovering.execute("CREATE TABLE ready(value INT)")
        assert not host.tick(now + 15)
        assert not host.registry.snapshot(deps["recover"]).discovery_error
        for offset in (20, 25):
            runs.extend(host.tick(now + offset))
            host.clock.drain()
        result = workload["report"]([busy, recovering], runs)
        assert result["commits"] == {"busy": 1, "recover": 1}
        assert result["uncommitted"] == 1
        assert result["duplicate_slots"] == result["unexpected"] == 0
        assert not host.tick(now + 10)
