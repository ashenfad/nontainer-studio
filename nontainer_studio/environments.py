"""Authoring resources. Published applications keep their own profiles."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

from nontainer.apps import with_services
from nontainer.environments import environment_scope

from .app_schedules import JobDb
from .session import Db


def _test_db(scope, path: Path, live: Db | None = None) -> Db:
    # Sessions can share a database, so key by its backing file.
    path = path.resolve()

    def create():
        db = Db(":memory:", live=live)
        try:
            if scope.copy_live:
                # Read only committed data, including for the root session.
                # SQLite backup retries BUSY and LOCKED beyond the connection
                # timeout. Bound retries while the scope is creating a resource.
                deadline = time.monotonic() + 1

                def progress(status, remaining, total):
                    if status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
                        raise TimeoutError("timed out copying the live database")

                with closing(
                    sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
                ) as source:
                    source.backup(db._c, pages=256, progress=progress, sleep=0.05)
            return db
        except BaseException:
            db.close()
            raise

    return scope.resource(("studio.sqlite", path), create, Db.close)


class TestDatabase:
    """Compatibility for live Python's testdb. Follow resets on warm workers."""

    def __init__(self, live):
        self._live = live
        self._ws = None

    def _bind(self, ws):
        self._ws = ws

    def _unbind(self):
        self._ws = None

    @contextmanager
    def _selected(self):
        with environment_scope(self._ws, "test") as scope:
            yield _test_db(scope, Path(self._live._path), self._live)

    def reset(self, copy=False):
        with self._selected() as db:
            db.reset(copy=copy)

    def execute(self, sql, params=()):
        with self._selected() as db:
            db.execute(sql, params)

    def executemany(self, sql, rows):
        with self._selected() as db:
            db.executemany(sql, rows)

    def query(self, sql, params=()):
        with self._selected() as db:
            return db.query(sql, params)


def authoring_profile(registry, python, view):
    objects = dict(python.host_objects)
    live = objects["db"]
    legacy = TestDatabase(live)
    objects["testdb"] = legacy

    def trial(ctx):
        db = _test_db(ctx.scope, Path(live._path), live)
        grants = {"db": db, "testdb": db}
        if "agex_stand_in" in objects:
            grants.update(
                agex=objects["agex_stand_in"], agex_stand_in=objects["agex_stand_in"]
            )
        return grants

    config = replace(
        python,
        host_objects={},
        environments={"live": lambda ctx: objects, "test": trial},
    )
    if view is None:
        return config

    def path(ctx):
        # Read one manifest snapshot. A provider need not have a running
        # session, and opening it here could contend with its workspace lock.
        rel = registry._db_of(ctx.target, registry._manifest())
        if not rel:
            raise PermissionError("provider database unavailable")
        return registry._store.path / rel

    def live_service(ctx):
        return {"db": JobDb(path(ctx))}

    def test_service(ctx):
        return {"db": JobDb(_test_db(ctx.scope, path(ctx)))}

    # Never copy the caller's agent, tasks, web or media into a provider.
    provider = replace(
        config,
        isolation="kernel" if config.isolation == "kernel" else "process",
        environments={"live": live_service, "test": test_service},
    )
    return with_services(config, view, provider=provider)
