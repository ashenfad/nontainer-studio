"""Measure published jobs and concurrent visitors in a disposable Studio.

PYTHONPATH=. python benchmarks/app_schedules.py --seconds 69
"""

import argparse
import json
import math
import platform
import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import median
from threading import Event
from unittest.mock import patch

from nontainer.apps import AppRuntime
from nontainer.apps.schedules import AppScheduleRecord
from starlette.testclient import TestClient

from nontainer_studio.server import build_app
from nontainer_studio.sessions import Registry

CASES = ("baseline", "default", "limited", "aligned", "split")
POST = """from host import db
def post(req):
    db.execute("INSERT INTO ticks VALUES (?, ?, ?, "
               "strftime('%s','now') + substr(strftime('%f','now'),3))",
               (req.cron.id, req.cron.due, req.cron.fire))
    return {"ok": True}
"""
GET = """from host import db
def get(req):
    return {"ticks": db.query("SELECT count(*) FROM ticks")[0][0]}
"""


def distribution(samples):
    ordered = sorted(samples)
    if not ordered:
        return {"n": 0}
    return {
        "n": len(samples),
        "p50_ms": round(ordered[math.ceil(len(samples) * 0.5) - 1] * 1000, 2),
        "p95_ms": round(ordered[math.ceil(len(samples) * 0.95) - 1] * 1000, 2),
        "max_ms": round(ordered[-1] * 1000, 2),
    }


def publish(reg, name, jobs, *, require_ready=False):
    session = reg.open(name)
    session.db.execute(
        "CREATE TABLE ticks(name TEXT, due TEXT, fire TEXT, written REAL)"
    )
    rows = [dict(id=key, every=period, route="_tick") for key, period in jobs.items()]
    check = 'db.query("SELECT * FROM ready"); ' if require_ready else ""
    session.ws.files.write(
        "app/api/_cron.py", f"from host import db\ndef get(): {check}return {rows!r}"
    )
    session.ws.files.write("app/api/_tick.py", POST)
    session.ws.files.write("app/api/count.py", GET)
    session.ws.files.write("app/index.html", "<title>Counter</title>")
    app = reg.publish(name)
    reg.app_schedule_status(app["token"], "enable")
    return session.db, app["url"] + "api/count"


def setup(reg, case, jobs):
    # Only this disposable registry allows sub-minute jobs. Keep the real
    # clock, workers, database monitors and execution budgets.
    if case in ("limited", "aligned", "split"):
        reg.app_schedules.registry.min_interval = 10
    if case == "aligned":
        # Deliberately exceed the one-fast-interval Studio policy to stress dispatch.
        reg.app_schedules.registry.max_fast_intervals = jobs
    fast = {f"fast-{i:02}": "10s" for i in range(jobs)} if case != "baseline" else {}
    databases = []
    if case == "split":
        for key, period in fast.items():
            db, _ = publish(reg, key, {key: period})
            databases.append(db)
        fast = {}
    db, url = publish(reg, "ordinary", {**fast, "minute": "1m"})
    return [*databases, db], url


def visit(client, url, end, period):
    if period is None:
        time.sleep(max(0, end - time.monotonic()))
        return distribution([]), 0
    elapsed = []
    errors = 0
    deadline = time.monotonic()
    while deadline < end:
        time.sleep(max(0, deadline - time.monotonic()))
        before = time.monotonic()
        if before >= end:
            break
        response = client.get(url)
        elapsed.append(time.monotonic() - before)
        if response.status_code != 200 or "ticks" not in response.json():
            errors += 1
        # Never flood the service with catch-up visits.
        deadline = max(deadline + period, time.monotonic())
    return distribution(elapsed), errors


def report(databases, runs, end=math.inf):
    # Read independently of the page and the bounded registry history.
    rows = [row for db in databases for row in db.query("SELECT * FROM ticks")]
    # Finish a poll already in flight at shutdown, but keep later due
    # slots out of the requested window, including their eventual writes.
    after = sum(run.due > end for run in runs)
    runs = [run for run in runs if run.due <= end]
    rows = [row for row in rows if datetime.fromisoformat(row[1]).timestamp() <= end]
    counts = Counter((name, due) for name, due, _, _ in rows)
    result = {
        "after_window": after,
        "commits": dict(Counter(name for name, *_ in rows)),
        "duplicate_slots": len(rows) - len(counts),
        "uncommitted": len({r.fire for r in runs} - {row[2] for row in rows}),
        "unexpected": len({row[2] for row in rows} - {r.fire for r in runs}),
        "coalesced": sum(r.coalesced for r in runs),
    }
    for group in ("minute", "fast"):
        result[group + "_start_lag"] = distribution(
            [r.started - r.due for r in runs if r.id.startswith(group)]
        )
        result[group + "_write_lag"] = distribution(
            [
                written - datetime.fromisoformat(due).timestamp()
                for name, due, _, written in rows
                if name.startswith(group)
            ]
        )
    return result


def measure(case, seconds, jobs, period):
    with tempfile.TemporaryDirectory() as path:
        reg = Registry(store=Path(path), model_factory=lambda *a: None)
        reg._build_agent = lambda *a, **kw: None
        host = reg.app_schedules
        runs, polls, failures = [], [], []
        tick = host.tick

        ready = Event()
        reads = Counter()
        reconcile = host.registry.reconcile

        def measured_read(view, entries, *, validate_route, now):
            # After activation the workload only writes via scheduled POST.
            # Count refreshes without a pending occurrence separately.
            if ready.is_set():
                reads["due" if view.candidates(now) else "idle"] += 1
            return reconcile(view, entries, validate_route=validate_route, now=now)

        def observed():
            if not ready.is_set():
                return []
            before = time.monotonic()
            try:
                launched = tick()
            except Exception as exc:
                # The host logs exceptions and continues; fail this sample.
                failures.append(str(exc))
                raise
            polls.append(time.monotonic() - before)
            runs.extend(launched)
            return launched

        with (
            patch.object(host, "tick", observed),
            patch.object(host.registry, "reconcile", measured_read),
            TestClient(build_app(reg), raise_server_exceptions=False) as client,
        ):
            databases, url = setup(reg, case, jobs)
            if period is not None:
                client.get(url).raise_for_status()
            start = time.time()
            until = time.monotonic() + seconds
            # Give every definition the same first discovery time, including
            # the jobs spread across distinct publications.
            for _ in range(len(host.desired)):
                if tick(start):
                    raise RuntimeError("interval fired at activation")
                if all(
                    host.registry.snapshot(dep).discovery_error is None
                    for dep in host.desired
                ):
                    break
            else:
                raise RuntimeError("incomplete first discovery")
            ready.set()
            visitors, errors = visit(client, url, until, period)
            host.stop.set()
            host.thread.join()
            host.clock.drain()
            if failures:
                raise RuntimeError(f"clock tick failed: {failures[0]}")
            views = [host.registry.snapshot(dep) for dep in host.desired]
            if any(v.discovery_error for v in views):
                raise RuntimeError([v.discovery_error for v in views])
            expected = {
                key: max(0, math.floor((start + seconds - spec.cutoff) / spec.every))
                for v in views
                for key, spec in v.schedules.items()
            }
            return {
                "case": case,
                "seconds": seconds,
                "jobs": jobs if case != "baseline" else 0,
                "visit_period_s": period,
                "system": platform.platform(),
                "python": platform.python_version(),
                "min_interval_s": host.registry.min_interval,
                "visitors": visitors,
                "visitor_errors": errors,
                "polls": distribution(polls),
                "discovery_reads": dict(reads),
                "rejected": {k: msg for v in views for k, msg in v.errors.items()},
                "expected": expected,
                **report(databases, runs, start + seconds),
            }


def retention(jobs, step, repeats=25):
    """Measure status and idle ticks after one synthetic day of decisions."""
    with (
        tempfile.TemporaryDirectory() as path,
        closing(Registry(store=Path(path), model_factory=lambda *a: None)) as reg,
    ):
        reg._build_agent = lambda *a, **kw: None
        host = reg.app_schedules
        registry = host.registry
        if step == 10:
            registry.min_interval = step
            registry.max_fast_intervals = jobs
        rows = {f"job-{i:02}": f"{step}s" for i in range(jobs)}
        publish(reg, "ordinary", rows)
        (token,) = reg._manifest()["apps"]
        (deployment,) = host.desired
        start = int(time.time()) + 1.125
        if host.tick(start):
            raise RuntimeError("interval fired at activation")
        doc = registry._doc(deployment)
        day = 86400
        now = start + day

        def seed(state, read):
            for offset in range(step, day + 1, step):
                due = start + offset
                for index, name in enumerate(rows):
                    state["through"][name] = due
                    registry._record(
                        state,
                        AppScheduleRecord(
                            state["version"],
                            name,
                            due,
                            f"{offset:056x}{index:08x}",
                            "ok",
                            due,
                            due,
                            None,
                        ),
                    )
            return None, {}, set()

        doc.change(seed)
        samples = []
        for _ in range(repeats + 1):
            before = time.process_time()
            status = reg.app_schedule_status(token)
            middle = time.process_time()
            runs = host.tick(now)
            after = time.process_time()
            if (
                runs
                or status["discovery_error"]
                or {row["id"]: row["next_due"] for row in status["schedules"]}
                != dict.fromkeys(rows, now + step)
            ):
                raise RuntimeError("incorrect schedule progress")
            samples.append((middle - before, after - middle))
        view = registry.snapshot(deployment)
        if any(len(view.claims[name]) != day // step for name in rows):
            raise RuntimeError("incorrect retention")
        return dict(
            jobs=jobs,
            period_s=step,
            repeats=repeats,
            retained_slots=jobs * (day // step),
            state_bytes=len(registry.store.repo.store.get(doc._state_key)),
            status_cpu_ms=round(median(s[0] for s in samples[1:]) * 1000, 3),
            idle_cpu_ms=round(median(s[1] for s in samples[1:]) * 1000, 3),
            system=platform.platform(),
            python=platform.python_version(),
        )


def faults(seconds):
    """Real worker saturation, a busy writer and a broken discovery read."""
    with (
        tempfile.TemporaryDirectory() as path,
        closing(Registry(store=Path(path), model_factory=lambda *a: None)) as reg,
    ):
        reg._build_agent = lambda *a, **kw: None
        host = reg.app_schedules
        host.registry.min_interval = 10
        dbs = {}
        for name in ("slow", "healthy", "busy", "recover", "control"):
            dbs[name], _ = publish(
                reg,
                name,
                {name: "1m" if name == "control" else "10s"},
                require_ready=name == "recover",
            )
        apps = {e["session"]: e for e in reg._manifest()["apps"].values()}
        dbs["healthy"].execute("CREATE TABLE changes(value INT)")
        dbs["healthy"].execute("INSERT INTO changes VALUES (0)")
        delayed = Event()
        dispatch = AppRuntime.dispatch_scheduled

        def slow(runtime, route, **kwargs):
            if kwargs["id"] == "slow" and not delayed.is_set():
                delayed.set()
                time.sleep(25)
            return dispatch(runtime, route, **kwargs)

        def view(name):
            return host.registry.snapshot(apps[name]["deployment"])

        runs, controls = [], {}
        changes = 0
        recovery = False
        with (
            closing(sqlite3.connect(dbs["busy"]._path)) as blocker,
            patch.object(AppRuntime, "dispatch_scheduled", slow),
        ):
            blocker.execute("BEGIN IMMEDIATE")
            start = time.monotonic()
            while time.monotonic() - start < seconds:
                dbs["healthy"].execute("UPDATE changes SET value=value+1")
                changes += 1
                runs.extend(host.tick())
                if blocker.in_transaction and view("busy").stats.get("busy"):
                    blocker.rollback()
                if not recovery and time.monotonic() - start >= 7:
                    dbs["recover"].execute("CREATE TABLE ready(value INT)")
                    recovery = True
                if delayed.is_set() and not controls and view("control").schedules:
                    for action in ("pause", "resume", "disable"):
                        before = time.monotonic()
                        reg.app_schedule_status(
                            apps["control"]["token"],
                            action,
                            None if action == "disable" else "control",
                        )
                        controls[action] = round((time.monotonic() - before) * 1000, 2)
                time.sleep(1)
            host.clock.drain()
        stats = {
            name: view(name).stats[name]
            for name in ("slow", "busy", "recover", "healthy")
        }
        return dict(
            case="faults",
            seconds=seconds,
            changes=changes,
            controls_ms=controls,
            discovery_failures=host.clock.discovery_stats(
                apps["recover"]["deployment"]
            ).failures,
            failures={k: s.failures for k, s in stats.items()},
            last={k: s.last.state for k, s in stats.items()},
            overlaps=stats["slow"].overlaps,
            overruns=stats["slow"].overruns,
            **report(dbs.values(), runs),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument(
        "--retention",
        action="store_true",
        help="measure idle ticks and status after one synthetic day instead of running visitors",
    )
    parser.add_argument("--seconds", type=int, default=69)
    parser.add_argument("--jobs", type=int, default=10)
    parser.add_argument(
        "--visits-per-second",
        type=int,
        default=1,
        help="serial requests per second, 0 for no visitors",
    )
    parser.add_argument(
        "--faults",
        action="store_true",
        help="exercise fault recovery for at least 45 seconds",
    )
    args = parser.parse_args()
    if args.faults:
        if args.seconds < 45 or args.case or args.retention:
            parser.error("use --faults alone with --seconds >= 45")
        print(json.dumps(faults(args.seconds), sort_keys=True))
        return
    if args.seconds < 1 or not 1 <= args.jobs <= 999 or args.visits_per_second < 0:
        parser.error(
            "use positive seconds, 1 to 999 fast jobs and a nonnegative visitor rate"
        )
    if args.retention:
        for step in (60, 10):
            print(json.dumps(retention(args.jobs, step), sort_keys=True), flush=True)
        return
    period = 1 / args.visits_per_second if args.visits_per_second else None
    for case in args.case or CASES:
        print(
            json.dumps(
                measure(case, args.seconds, args.jobs, period),
                sort_keys=True,
            ),
            flush=True,
        )


if __name__ == "__main__":
    main()
