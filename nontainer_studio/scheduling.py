"""The Studio host for nontainer's scheduled terminal commands."""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import contextmanager
from dataclasses import asdict

from nontainer.adapters.wssessions import scheduled_directory
from nontainer.schedule_fires import kill_fires, run_fire
from nontainer.scheduler import Scheduler

from . import curator, wake_budget
from .config import directory_enabled
from .terminal_delegation import TerminalSessions
from .turns import RESERVED_RETRY, watch_reports

log = logging.getLogger(__name__)


class StudioSchedules:
    def __init__(self, registry):
        self.registry = registry
        self.controls = registry.schedule_registry
        self.store = registry._store
        self.loop = asyncio.get_running_loop()
        self.stopping = False
        self._wakes = {}
        self._pending_wakes = set()
        self._deferred: dict[str, asyncio.TimerHandle] = {}
        self._active = set()
        self._active_lock = threading.Lock()
        self._manual = asyncio.Semaphore(2)
        self.clock = Scheduler(
            self.store,
            registry.schedule_sessions,
            registry=self.controls,
            open=self._open,
            on_result=self.finished,
            on_wake=self.signal,
        )

    def start(self):
        self.registry.defer_scheduled_wake = self.defer
        self.clock.start()
        self._startup = self.loop.create_task(self._wake_pending())

    async def close(self):
        with self._active_lock:
            self.stopping = True
            active = tuple(self._active)
        self.registry.defer_scheduled_wake = None
        for timer in self._deferred.values():
            timer.cancel()
        self._deferred.clear()
        self._startup.cancel()
        await asyncio.gather(self._startup, return_exceptions=True)

        def stop_clock():
            try:
                for name, fire_id in active:
                    kill_fires(self.store, name, registry=self.controls, fire=fire_id)
            finally:
                self.clock.close()

        await asyncio.to_thread(stop_clock)
        watches = tuple(self._wakes.values())
        for task in watches:
            task.cancel()
        await asyncio.gather(*watches, return_exceptions=True)

    @contextmanager
    def _open(self, name, fire):
        # Share the resident workspace so a turn woken by a fire reads
        # the land and keeps the foreground session's staged edits.
        active = name, fire.id
        with self._active_lock:
            if self.stopping:
                raise RuntimeError("Studio is stopping")
            self._active.add(active)
        try:
            with self.registry.schedule_session(name) as session:
                if self.registry.is_memory(name):
                    if (
                        not self.registry.curator
                        or fire.name != "review"
                        or fire.command != curator.COMMAND
                    ):
                        raise ValueError("Unexpected or disabled curator schedule")
                    yield scheduled_directory(
                        session.ws, self.registry.curator_directory
                    )
                    return
                helper = session.delegates
                directory = (
                    self.registry.session_directory if directory_enabled() else None
                )
                if isinstance(helper, TerminalSessions) and helper.fire_limit:
                    with helper.scheduled(fire.id, directory) as grant:
                        yield grant
                elif directory is not None:
                    yield scheduled_directory(session.ws, directory)
                else:
                    yield session.ws
        finally:
            with self._active_lock:
                self._active.discard(active)

    def finished(self, name, result):
        # The clock follows a notifying outcome with on_wake.
        if not result.wake:
            self.loop.call_soon_threadsafe(self._start_wake, name, False)

    def defer(self, name: str, ready: float) -> bool:
        """Recheck the held report even for a one-shot, without keeping a
        workspace open. Startup rediscovers pending reports after a restart.
        """
        if self.stopping or name in self._deferred:
            return False

        self._deferred[name] = self.loop.call_later(
            max(0.0, ready - wake_budget.now()), self._retry_deferred, name
        )
        return True

    def _retry_deferred(self, name):
        self._deferred.pop(name, None)
        self._start_wake(name)

    def signal(self, name):
        self.loop.call_soon_threadsafe(self._start_wake, name, True)

    def _start_wake(self, name, wake=True):
        if self.stopping:
            return
        task = self._wakes.get(name)
        if task is None:
            self._wakes[name] = self.loop.create_task(self._wake(name, wake))
        elif wake:
            self._pending_wakes.add(name)
            if (session := self.registry.get(name)) is not None:
                watch_reports(session, self.registry)

    async def _wake(self, name, wake):
        try:
            session = self.registry.get(name)
            if session is None:
                if not wake:
                    return

                # Recovery or startup can owe a note while the branch is closed.
                def opened():
                    if not self.store.exists(name) or not any(
                        note.hold and note.origin
                        for note in self.store.inbox(name).pending()
                    ):
                        return None
                    with self.registry.schedule_session(name) as session:
                        return session

                session = await asyncio.to_thread(opened)
            if (
                session is None
                or self.stopping
                or self.registry.get(name) is not session
            ):
                return
            watch_reports(session, self.registry)
            while session.schedule_only and self.registry.get(name) is session:
                for task in (session.turn_task, session.report_watch):
                    if task is not None and not task.done():
                        # A shutdown of the scheduler must not cancel an
                        # ongoing agent turn through its cleanup watcher.
                        await asyncio.wait((task,))
                if await asyncio.to_thread(self.registry.release_schedule, session):
                    return
                await asyncio.sleep(RESERVED_RETRY)
        except Exception:
            log.warning("could not reconcile scheduled session %s", name, exc_info=True)
        finally:
            self._wakes.pop(name, None)
            if name in self._pending_wakes:
                self._pending_wakes.discard(name)
                self._start_wake(name)

    async def _wake_pending(self):
        def pending():
            return [
                name
                for name in self.registry.schedule_sessions()
                if self.store.exists(name)
                and any(
                    note.hold and note.origin
                    for note in self.store.inbox(name).pending()
                )
            ]

        for name in await asyncio.to_thread(pending):
            self._start_wake(name)

    def list(self, session):
        snapshot = self.controls.statuses(session.name, root=session.ws.root)
        root = session.ws.root.rstrip("/")
        items = []
        for status in snapshot.schedules.values():
            spec = status.spec
            items.append(
                {
                    "name": spec.name,
                    "path": f"{root}/{spec.path}",
                    "command": spec.command,
                    "when": spec.when,
                    "timezone": spec.tz,
                    "next": status.next_due,
                    "until": spec.until,
                    "state": status.state,
                    "hold": status.hold.reason if status.hold else None,
                    "last": asdict(status.last) if status.last else None,
                    "at_home": spec.home == session.name,
                }
            )
        items.extend(
            {
                "name": error.name,
                "path": f"{root}/{error.path}",
                "state": "invalid",
                "error": error.message,
            }
            for error in snapshot.errors.values()
        )
        return sorted(items, key=lambda item: item["name"])

    def hold(self, session, name, held):
        self.controls.set_hold(session.name, name, "paused in Studio" if held else None)
        if held:
            kill_fires(self.store, session.name, name, registry=self.controls)

    async def run_now(self, session, name):
        async with self._manual:
            result = await asyncio.to_thread(
                run_fire,
                self.store,
                session.name,
                name,
                registry=self.controls,
                open=self._open,
                manual=True,
                root=session.ws.root,
            )
        if result.wake:
            self.signal(session.name)
        return result
