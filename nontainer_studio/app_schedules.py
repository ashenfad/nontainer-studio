"""The Studio host for frozen app schedules. One clock per store owner."""

from __future__ import annotations

import logging
import os
import secrets
import sqlite3
import threading
import time
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from nontainer import Ref, Store
from nontainer.apps import (
    AppRuntime,
    AppScheduleBudget,
    AppScheduleClock,
    AppScheduleRegistry,
    AppsConfig,
)
from nontainer.apps.dispatch import PUBLISH_EXCLUDE
from nontainer.errors import WorkspaceError
from nontainer.schedule_specs import format_duration

from .session import Db

LIVE_MIN_INTERVAL = 60
TEST_MIN_INTERVAL = 10

log = logging.getLogger(__name__)


def app_flags(ws):
    root = f"{ws.root}/app"
    fs = ws.files.fs
    scheduled = fs.isfile(f"{root}/api/_cron.py")
    return {
        "scheduled": scheduled,
        "headless": scheduled and not fs.isfile(f"{root}/index.html"),
    }


def app_files(studio, ws):
    root = f"{ws.root}/app"
    paths = studio._browser_files(ws)
    if ws.files.fs.isdir(root):
        excluded = tuple(f"{ws.root}/{p}" for p in PUBLISH_EXCLUDE)
        paths.update(
            path
            for path in ws.files.list(root, recursive=True)
            if not path.startswith(excluded) and ws.files.fs.isfile(path)
        )
    return paths


def _working_snapshot(studio, entry, stack):
    # Never give a live job the author's workspace, cache or host objects.
    # Materialize only the publishable files, once for both frozen runtimes.
    store = stack.enter_context(Store(memory=True))
    with studio._store.resolve(Ref(entry["session"], entry["head"])) as source:
        with store.open("working", autocommit=False, root=source.root) as copy:
            for path in app_files(studio, source):
                copy.files.write(path, source.files.read(path))
            copy.commit()
            ref = copy.ref
    return store, ref


def check_executor():
    if os.getenv("NONTAINER_STUDIO_EXECUTOR", "").lower() in ("dud", "dud-vm"):
        raise ValueError("App schedules require the local executor for hard deadlines.")


class VisitorHint:
    """A cached visitor can outlive clock.unwatch() and the old hint."""

    def __init__(self, clock, deployment):
        self._clock = clock
        self._deployment = deployment

    def changed(self):
        self._clock.hint(self._deployment).changed()


_READ_ACTIONS = (
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
)
_FORBIDDEN = (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_PRAGMA)


@contextmanager
def _connection(source, *, write=False):
    if isinstance(source, Db):
        # Borrow only Studio's in-memory test store. A test may have used
        # ATTACH through its own connection; never expose that to a job.
        if source._path != ":memory:":
            raise ValueError("expected testdb")
        with source._lock:
            con = source._c
            if any(
                row[2] or row[1] not in {"main", "temp"}
                for row in con.execute("PRAGMA database_list")
            ):
                raise ValueError("testdb must have no attached databases")
            with _bounded(con, write):
                yield con
        return
    mode = "rw" if write else "ro"
    with closing(
        sqlite3.connect(f"{source}?mode={mode}", uri=True, timeout=0.5)
    ) as con:
        if not write:
            con.execute("PRAGMA query_only=ON")
        with _bounded(con, write):
            yield con


@contextmanager
def _bounded(con, write):
    # A read-only main file alone still permits ATTACH, VACUUM INTO and
    # connection-changing pragmas. Only admit read operations for queries.
    def authorize(action, *_):
        allowed = action not in _FORBIDDEN if write else action in _READ_ACTIONS
        return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY

    deadline = time.monotonic() + (5 if write else 1)
    attached = con.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    length = con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4_000_000)
    con.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
    con.set_authorizer(authorize)
    try:
        with con:
            yield con
    finally:
        con.set_authorizer(None)
        con.set_progress_handler(None, 0)
        con.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, attached)
        con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, length)


class DiscoveryDb:
    """Query-only grant. Each call has exclusive use of a bounded connection."""

    def __init__(self, path: Path | Db):
        self._source = path if isinstance(path, Db) else path.resolve().as_uri()

    def query(self, sql: str, params: tuple = ()) -> list:
        with _connection(self._source) as con:
            rows = []
            size = 0
            for row in con.execute(sql, params):
                for value in row:
                    if isinstance(value, str):
                        value = value.encode()
                    size += max(8, len(value)) if isinstance(value, bytes) else 8
                if len(rows) >= 10000 or size > 4_000_000:
                    raise ValueError("scheduled query result too large")
                rows.append(row)
            return rows


class JobDb(DiscoveryDb):
    def execute(self, sql: str, params: tuple = ()) -> None:
        with _connection(self._source, write=True) as con:
            con.execute(sql, params)

    def executemany(self, sql: str, rows) -> None:
        with _connection(self._source, write=True) as con:
            con.executemany(sql, rows)


@dataclass
class _Watch:
    version: str
    ref: str
    db: str
    monitor: sqlite3.Connection
    resources: ExitStack
    revision: int | None = None

    def changed(self):
        # data_version changes on commits by *other connections*, including
        # forks, visitor requests and scheduled POSTs. Never touch testdb.
        revision = self.monitor.execute("PRAGMA data_version").fetchone()[0]
        old, self.revision = self.revision, revision
        return old != revision


@contextmanager
def scheduled_runtime(
    source, revision, python_config, database, registry, *, hint=None, log_sink=None
):
    """Run a frozen app from a private snapshot store or a publication."""
    python, config = _schedule_config(python_config, database, hint, registry.max_bytes)
    if isinstance(source, Store):
        workspace = source.resolve(revision, python=python, cache=False)
    else:
        workspace = source.open(revision, execute=True, python=python)
    with closing(workspace) as ws:
        yield AppRuntime(ws, config, frozen=True, log_sink=log_sink)


def _schedule_config(python_config, database, hint, max_bytes):
    if hint is None:
        db = DiscoveryDb(database)
        grants = {"db": db}
        config = AppsConfig(
            request_timeout=2,
            request_deadline=3,
            max_response_bytes=max_bytes,
        )
    else:
        db = JobDb(database)
        grants = {"db": db, "cron": hint}
        config = AppsConfig(
            request_timeout=20, request_tick_limit=40_000_000, request_deadline=30
        )
    python = replace(python_config(db, scheduled=True), host_objects=grants)
    return python, config


class _TestHint:
    def changed(self):
        # Simulation always rediscovers on the next command.
        pass


def simulation_profile(python_config):
    def select(draft, discovery):
        objects = draft.runtime.python_config.host_objects
        testdb = objects["db"]
        hint = None if discovery else _TestHint()
        python, apps = _schedule_config(python_config, testdb, hint, 1_000_000)
        return python, apps

    return select


class AppSchedules:
    def __init__(self, studio):
        self.studio = studio
        self.registry = AppScheduleRegistry(
            studio._store, min_interval=LIVE_MIN_INTERVAL, max_fast_intervals=1
        )
        self.clock = AppScheduleClock(
            self.registry,
            refresh=300,
            max_workers=2,
            max_discoveries=2,
            discovery_workers=2,
            budget=AppScheduleBudget(starts_per_second=1, burst=2),
        )
        # The manifest owner updates desired under Studio's lock. Only the
        # polling thread opens, replaces and retires the dedicated runtimes.
        self.desired = {}
        # Sessions without a schedule have no deployment. Check just their
        # branch heads until the first committed _cron.py appears.
        self.pending = {}
        # Private deployments stay tracked across removal of _cron.py.
        self.working = {}
        self.pinned = set()
        self.active = {}
        self.retired = []
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=self._run, name="studio-app-clock", daemon=True
        )

    def working_entry(self, name, row):
        """Project a session's committed app onto the same deployment contract."""
        return self._working_revision(
            dict(session=name, db=row["db"], **row.get("app_schedule", {}))
        )

    def _working_revision(self, entry):
        name = entry["session"]
        store = self.studio._store
        try:
            head = store.repo.branches.get(name)
            if head is None:
                raise ValueError("Working session has no committed revision.")
            before = entry.get("checked")
            if before == head:
                return entry
            if before and not self._app_changed(name, before, head):
                # Reuse both frozen workers across conversation and log commits.
                entry["checked"] = head
                return entry
            with store.resolve(Ref(name, head)) as tree:
                flags = app_flags(tree)
        except Exception as exc:
            # A separate binding fences off the old worker even if it is
            # already discovering. Retry on the next poll without retiring
            # the deployment or clearing its claims.
            return dict(
                entry,
                head=None,
                checked=None,
                current="working:unavailable",
                versions={},
                source_error=str(exc) or "Cannot read working revision.",
            )
        version = f"working:{head}"
        return dict(
            entry,
            head=head,
            checked=head,
            current=version,
            versions={version: dict(ref=head, **flags)},
            source_error=None,
        )

    def _app_changed(self, name, before, head):
        try:
            diff = self.studio._store.changes(Ref(name, before), Ref(name, head))
        except WorkspaceError:
            return True  # A restore may have lost the old head. Read afresh.
        roots = ("/workspace/app/",)
        if self.studio.apps.browser_libraries:
            roots += ("/workspace/shared/", "/workspace/vendor/")
        excluded = tuple(f"/workspace/{p}" for p in PUBLISH_EXCLUDE)
        return any(
            f.change != "metadata"
            and f.path.startswith(roots)
            and not f.path.startswith(excluded)
            for f in diff.files
        )

    def _find_new_apps(self):
        # Inspect frozen trees outside Studio's lock. A publish or deletion
        # removes the pending name before we can adopt a stale result.
        with self.studio._lock:
            pending = self.pending.copy()
        store = self.studio._store
        for name, checked in pending.items():
            try:
                head = store.repo.branches.get(name)
                if not head or head == checked:
                    continue
                with store.resolve(Ref(name, head)) as tree:
                    scheduled = app_flags(tree)["scheduled"]
                with self.studio._lock:
                    if name not in self.pending:
                        continue
                    if not scheduled:
                        self.pending[name] = head
                        continue
                    manifest = self.studio._manifest_strict()
                    if not manifest or not self.studio._working_owner(name, manifest):
                        continue
                    row = manifest["sessions"][name]
                    row.setdefault(
                        "app_schedule", {"deployment": secrets.token_hex(16)}
                    )
                    self.studio._save_manifest(manifest)
                    self.bind(self.working_entry(name, row))
            except Exception:
                log.exception("cannot inspect working app in %s", name)

    def _refresh_working(self):
        for entry in list(self.working.values()):
            updated = self._working_revision(entry)
            if updated is not entry:
                self.bind(updated)

    def bind(self, entry, *, remove=False):
        """Caller holds Studio's lock. Never wait for a clock tick here."""
        deployment = entry["deployment"]
        version = entry["current"]
        self.pending.pop(entry.get("session"), None)
        if not remove and "head" in entry:
            self.working[entry["session"]] = entry
        else:
            self.working.pop(entry.get("session"), None)
        scheduled = entry["versions"].get(version, {}).get("scheduled", False)
        if (
            not scheduled
            and not entry.get("source_error")
            and not self.registry.snapshot(deployment)
        ):
            return  # A page without schedules needs no scheduler state.
        view = self.registry.bind(
            deployment, version, enabled=not remove, now=time.time()
        )
        # Retire only holds created by Studio's former manual controls.
        for name, reason in view.holds.items():
            if reason == "paused in Studio":
                self.registry.set_hold(deployment, name, None)
        if remove:
            self.desired.pop(deployment, None)
        elif entry.get("source_error"):
            self.registry.suspend(view, entry["source_error"])
            self.desired.pop(deployment, None)
        elif scheduled:
            try:
                check_executor()
            except ValueError as exc:
                self.registry.suspend(view, str(exc))
                self.desired.pop(deployment, None)
                return
            self.desired[deployment] = entry
        else:
            self.desired.pop(deployment, None)
            self.registry.reconcile(
                view, [], validate_route=lambda _: None, now=time.time()
            )

    def _run(self):
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("app schedule tick failed")
            self.stop.wait(1)

    def _watch(self, deployment, entry):
        version, rel = entry["current"], entry["db"]
        path = self.studio._store.path / rel
        with ExitStack() as stack:
            if "head" in entry:
                source, revision = _working_snapshot(self.studio, entry, stack)
            else:
                source = self.studio._store.publication(entry["pub"])
                if source is None:
                    raise ValueError("Published app is missing from the store.")
                revision = version
            monitor = stack.enter_context(
                closing(
                    sqlite3.connect(
                        path.resolve().as_uri() + "?mode=ro",
                        uri=True,
                        timeout=0.1,
                        check_same_thread=False,
                    )
                )
            )
            args = (
                source,
                revision,
                self.studio._python_config,
                path,
                self.registry,
            )
            reader = stack.enter_context(scheduled_runtime(*args))
            worker = stack.enter_context(
                scheduled_runtime(*args, hint=self.clock.hint(deployment))
            )
            self.clock.watch(deployment, version, discovery=reader, jobs=worker)
            return _Watch(
                version,
                entry["versions"][version]["ref"],
                rel,
                monitor,
                stack.pop_all(),
            )

    def tick(self, now=None):
        self._find_new_apps()
        with self.studio._lock:
            self._refresh_working()
            desired = self.desired.copy()
            self.pinned.update(entry["db"] for entry in desired.values())
        for deployment, entry in desired.items():
            target = self.active.get(deployment)
            # A deleted version name can be published again between ticks.
            current = entry["current"]
            if (
                not target
                or target.version != current
                or target.ref != entry["versions"][current]["ref"]
            ):
                view = self.registry.snapshot(deployment)
                try:
                    replacement = self._watch(deployment, entry)
                except Exception as exc:
                    if view.enabled and view.version == entry["current"]:
                        self.registry.suspend(view, str(exc))
                    continue
                if target:
                    self.retired.append((deployment, target))
                self.active[deployment] = target = replacement
            try:
                if target.changed():
                    self.clock.hint(deployment).changed()
            except sqlite3.Error:
                log.warning("could not inspect app db revision", exc_info=True)
        runs = self.clock.tick(now)
        for deployment in self.active.keys() - desired.keys():
            try:
                self.clock.unwatch(deployment)
            except RuntimeError:
                continue  # cancellation in progress
            self.retired.append((deployment, self.active.pop(deployment)))
        for deployment, target in self.retired.copy():
            running = self.registry.snapshot(deployment).running.values()
            if not any(job.version == target.version for job in running):
                target.resources.close()
                self.retired.remove((deployment, target))
        with self.studio._lock:
            self.pinned = {t.db for t in self.active.values()} | {
                t.db for _, t in self.retired
            }
        return runs

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join()
        self.clock.close()
        for target in [*self.active.values(), *(t for _, t in self.retired)]:
            target.resources.close()


def _run_row(run):
    return dict(
        id=run.id,
        version=run.version,
        due=run.due,
        started=run.started,
        coalesced=run.coalesced,
    )


def schedule_names(view):
    return set().union(view.schedules, view.errors, view.running, view.holds)


def status(entry, view, *, deferred=None, discovery=None):
    now = time.time()
    scheduled = entry["versions"].get(entry["current"], {}).get("scheduled", False)
    result = dict(
        enabled=scheduled,
        source="working" if "head" in entry else "published",
        version=entry["current"],
        discovering=scheduled,
        discovery_error=None,
        discovery=asdict(discovery) if discovery else None,
        claim_bytes=view.claim_bytes if view else 0,
        schedules=[],
        history=[],
        ignored={},
    )
    if view is None:
        return result
    pending = view.enabled and view.discovery_error == "awaiting discovery"
    result.update(
        discovering=pending and scheduled,
        discovery_error=view.discovery_error if view.enabled and not pending else None,
        ignored=view.ignored,
    )
    last = {}
    for record in view.history:
        row = dict(
            **_run_row(record),
            finished=record.finished,
            state=record.state,
            error=record.error,
        )
        result["history"].append(row)
        last.setdefault(record.id, row)
    for name in sorted(schedule_names(view)):
        stats = view.stats.get(name)
        metrics = asdict(stats) if stats else None
        if metrics:
            # Use the same public projection for records outside history.
            metrics.pop("last")
            record = stats.last
            last[name] = dict(
                **_run_row(record),
                finished=record.finished,
                state=record.state,
                error=record.error,
            )
        spec = view.schedules.get(name)
        run = view.running.get(name)
        due = None
        if (
            spec
            and view.enabled
            and not view.discovery_error
            and name not in view.holds
        ):
            if spec.at is None:
                due = spec.next_after(max(now, view.through.get(name, now)))
            elif (
                spec.at not in view.claims.get(name, ())
                and (not run or run.due != spec.at)
                and (view.resumed is None or spec.at >= view.resumed)
                and now <= spec.at + spec.late
            ):
                due = spec.at
        result["schedules"].append(
            dict(
                id=name,
                cron=spec and spec.cron,
                every=format_duration(spec.every) if spec and spec.every else None,
                at=spec and spec.at,
                tz=spec and spec.tz,
                next_due=due,
                deferred=asdict(deferred[name])
                if deferred and name in deferred
                else None,
                hold=view.holds.get(name),
                error=view.errors.get(name),
                running=_run_row(run) if run else None,
                last=last.get(name),
                stats=metrics,
            )
        )
    return result


def author_status(report, name, *, scheduled, draft_differs):
    """One job from View runs, with UTC times suitable for terminal use."""
    row = next((r for r in report["schedules"] if r["id"] == name), {})
    enabled = report["enabled"]
    if not scheduled:
        state = "no_schedule_file"
    elif report["discovering"]:
        state = "discovering"
    elif report["discovery_error"]:
        state = "discovery_failed"
    elif row.get("error"):
        state = "invalid"
    elif row.get("hold"):
        state = "paused"
    elif row.get("running"):
        state = "running"
    elif row.get("deferred"):
        state = "deferred"
    elif row.get("next_due") is not None:
        state = "scheduled"
    elif row.get("at") is not None:
        state = "finished"
    else:
        state = "unknown_id"

    def utc(timestamp):
        if timestamp is not None:
            return (
                datetime.fromtimestamp(timestamp, UTC)
                .isoformat()
                .replace("+00:00", "Z")
            )

    def times(record):
        if record:
            return {
                k: utc(v) if k in ("due", "started", "finished", "since") else v
                for k, v in record.items()
            }

    # A failed or pending discovery preserves the previous version's
    # definitions. Only attribute validated timing and errors to this one.
    current = (
        scheduled
        and enabled
        and not report["discovering"]
        and not report["discovery_error"]
    )
    return dict(
        id=name,
        state=state,
        source=report["source"],
        version=report["version"],
        draft_differs=draft_differs,
        enabled=enabled,
        discovery_error=report["discovery_error"],
        every=row.get("every") if current else None,
        cron=row.get("cron") if current else None,
        tz=row.get("tz") if current else None,
        at=utc(row.get("at")) if current else None,
        error=row.get("error") if current else None,
        hold=row.get("hold"),
        next_due=utc(row.get("next_due")) if current else None,
        deferred=times(row.get("deferred")) if current else None,
        running=times(row.get("running")),
        last=times(row.get("last")),
    )
