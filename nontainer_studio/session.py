"""One session as the server holds it: its workspace, agent, transcript
and queues, the app db it serves, and what its transcript says has been
delivered.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nontainer import Workspace
from nontainer.apps import AppRuntime
from nontainer.errors import (
    JobRunning,
    SessionIdError,
    SessionsError,
)
from nontainer.inbox import Inbox, Note

from .calls import CallContext
from .config import _delegate_wakes

_CALL_NOTE = re.compile(r"^call-([^-]+)-(?:end\..*|lost)$")
"""The id nontainer gives the note about a call: ``call-<id>-end.<owner>``
for one that came back early and has ended, ``call-<id>-lost`` for one
whose process died."""

END_NOTE_GRACE = 2.0
"""Seconds to wait, once a call has ended, for the note saying how it
ended: nontainer records a call's end in the call table before it puts
that note in the inbox."""

log = logging.getLogger(__name__)

MAX_EVENTS = 10_000  # in-MEMORY tail window, not a lifetime cap


class SweptSessionError(SessionIdError):
    """A name that names nothing openable: the delegates record still
    lists it, and its branch is gone.

    A ``SessionIdError`` because it is the same kind of answer — this
    name cannot become a session — and its own class because the
    reason differs and the answer a server gives differs with it: a
    malformed name is the caller's mistake, where this is a name that
    was valid and whose state has since been collected.
    """


class ReservedSessionError(SessionIdError):
    """A name a published app still names as its origin session.

    The session was deleted and its app row was kept on purpose: an app
    outlives the session that built it. The row names that session, and
    every later publish, the transcript marker and branching from a
    version read that name. A fresh session opened under it would
    publish over the dead session's URL and serve its database, so the
    name stays taken for as long as the app is published; unpublishing
    hands it back.
    """


# streamed chunk events — the only types that compact (a merged run is
# indistinguishable from one big delta, so clients need no special case)
_DELTA_TYPES = ("text", "thinking")


def _compact(events: list[dict]) -> list[dict]:
    """Merge contiguous same-type delta runs into single events. The
    merged event keeps the FIRST seq of its run (monotonicity for
    followers). Delta granularity is a wire concern; storing it 1:1
    inflated logs 10-40x — a reasoning turn is thousands of chunks."""
    out: list[dict] = []
    for e in events:
        t = e.get("type")
        if out and t in _DELTA_TYPES and out[-1].get("type") == t:
            out[-1] = {
                **out[-1],
                "delta": out[-1].get("delta", "") + e.get("delta", ""),
            }
        else:
            out.append(e)
    return out


class Db:
    """A tiny thread-safe SQLite store, injected as ``db`` (the
    webapp.py idiom). Frozen serving calls handlers concurrently, so
    the store owns its own locking."""

    def __init__(self, path: str | Path, *, live: "Db | None" = None) -> None:
        """``live`` makes this a test store standing in for that one:
        what ``reset(copy=True)`` copies."""
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._path = str(path)
        self._c = sqlite3.connect(self._path, check_same_thread=False)
        self._lock = threading.Lock()
        self._live = live

    def execute(self, sql: str, params: tuple = ()) -> None:
        """A write (INSERT/UPDATE/CREATE TABLE); commits."""
        with self._lock:
            self._c.execute(sql, params)
            self._c.commit()

    def executemany(self, sql: str, rows: Iterable[tuple]) -> None:
        """A bulk write — one commit for the whole batch. The obvious
        sqlite3 API agents reach for when loading a dataset; without
        it they fall back to hand-escaped literal INSERT strings."""
        with self._lock:
            self._c.executemany(sql, rows)
            self._c.commit()

    def query(self, sql: str, params: tuple = ()) -> list:
        """A read (SELECT); returns a list of row tuples."""
        with self._lock:
            return self._c.execute(sql, params).fetchall()

    def reset(self, copy: bool = False) -> None:
        """Drop every table, so the store reads as new. What a test
        calls first on ``testdb``, the in-memory store handed to
        ``call(..., db=testdb)``, so no test seeds rows into the live
        store every published version serves over and none inherits
        the last test's rows.

        ``copy=True`` makes it a copy of the live store instead: every
        table and row, as they are now. A browser check wants realistic
        data, and an empty test store made seeding it a chore an agent
        skipped by checking against the live store and restoring it by
        hand. A copy is the live data with none of that: write to it
        freely, and the live store never sees it. A migration can be
        tried on one first, too.

        Refused on a store that is not in memory: that is the live
        store, and emptying it would empty the app."""
        if self._path != ":memory:":
            raise PermissionError(
                "reset() empties a test store, and this is the live db: "
                "every published version serves over it. To test, use "
                "testdb (testdb.reset(), or testdb.reset(copy=True) for a "
                "copy of this one)."
            )
        if copy:
            if self._live is None:
                raise ValueError("this store has no live store to copy")
            # The live store first, always: no other path holds both.
            with self._live._lock, self._lock:
                self._live._c.backup(self._c)
            return
        with self._lock:
            names = [
                row[0]
                for row in self._c.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            for name in names:
                self._c.execute(f'DROP TABLE IF EXISTS "{name}"')
            self._c.commit()

    def close(self) -> None:
        with self._lock:
            self._c.close()


def _read_log(log_path: Path | None) -> list[dict]:
    """A transcript log, whole, compacted (torn last lines from a
    crash are skipped, not fatal). Legacy logs predate stored seqs and
    compaction: seqs are assigned by line position (which is what
    truncate events' `to` referenced back then), and the granular
    delta runs collapse on the way in."""
    if log_path is None or not log_path.exists():
        return []
    events = []
    for line in log_path.read_text().splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    for i, e in enumerate(events):
        e.setdefault("seq", i)
    return _compact(events)


@dataclass
class Session:
    name: str
    ws: Workspace
    runtime: AppRuntime
    driver: Any
    """The loop this session's turns drive (``drivers.TurnDriver``),
    rebuilt on a model switch."""
    db: Db
    turn_lock: threading.Lock
    model: str | None = None
    """This session's model spec (``provider:model``). Switchable mid-
    session — chat memory lives in the db keyed by session_id, so a
    rebuilt driver keeps the conversation."""
    """One agent turn at a time per session — chat 409s while a turn
    runs. Turns run as server-side tasks decoupled from the HTTP
    request, so disconnects/reloads/session switches never abort work."""

    turn_task: Any = None
    """The running turn's asyncio task. Held so the event loop's weak
    reference isn't the only one (the classic create_task GC footgun)."""

    loop: str = "agno"
    """The loop the session runs on, ``agno`` or ``agex``: the one that
    wrote its conversation (see ``Registry._loop_of``)."""

    run_id: str | None = None
    """The running turn's run id, as soon as the stream reveals it —
    the handle the stop button cancels by."""

    cut_reason: str | None = None
    """Why the running turn's task is being cut, when that is a stop
    rather than the studio shutting down: what its run is kept with."""

    turn_started: float = 0.0
    """When the session's latest turn began (``time.time()``): the
    delegates a stop takes with it are the ones asked for since."""

    running_call: tuple[str, float] | None = None
    """The tool call in flight, by name and when it started
    (``time.monotonic()``): what a stop waits on when it waits."""

    stop_watch: Any = None
    """The task interrupting the running call after a stop, until the
    turn ends (``turns.stop``)."""

    wsgit: bool = False
    """Whether the agent can type ``ws-git`` in this session's terminal:
    ``NONTAINER_STUDIO_WSGIT`` and then ``register_wsgit``'s own answer,
    kept rather than re-derived. The second is False where the executor
    can neither run an injected command nor ferry a ``ws-*`` verb into a
    guest. What teaches the verb reads this."""

    call_context: CallContext = field(default_factory=CallContext)
    """What the loop was built with for calls: the voice on a call about
    this session, and whether its conversation holds messages that came
    by voice. A turn rebuilds the loop as it starts when these are out
    of date (``CallsMixin.fit_to_call``)."""

    delegates: Any = None
    """This session's ``nontainer.sessions.Sessions`` — the job table
    over the delegates it forked, and the object the ``sessions`` tool
    was registered against. Built here rather than left to the adapter
    because the studio owns both ends of it: notification (a rail
    indicator, the answer injected next turn) reads these jobs, and
    closing the session has to join their workers."""

    in_turn: bool = False
    """Whether the holder of ``turn_lock`` is an agent turn.

    The lock is also taken as a RESERVATION — a publish holds it so
    that nothing lands between the tag it writes and the marker it
    appends — and the difference matters to a message that arrives
    meanwhile: a turn will read it at its next tool result, where a
    reservation has no delivery to make, so a message arriving then is
    refused rather than left queued for nobody.
    """

    undone_delegates: set = field(default_factory=set)
    """Delegates an edit unsaid: asked after the message it rewound to,
    so the conversation that exists now never asked for them. Their
    answers are never delivered and they are listed nowhere; their
    branches stay, and age out like any other."""

    wakes_left: int = field(default_factory=_delegate_wakes)
    """Turns delegates' answers may still start before the human speaks
    again (see ``_delegate_wakes``)."""

    wake_ok: bool = True
    """False after a turn the human stopped or that errored, until they
    send a message: a stopped session must stay stopped, and an answer
    arriving must not take the stop back."""

    wake_cap_noted: bool = False
    """Whether the human has been told that answers are waiting because
    the wake budget is spent, so the notice is said once."""

    def human_spoke(self) -> None:
        """A message from the human: waking may start again, with a full
        budget."""
        self.wake_ok = True
        self.wakes_left = _delegate_wakes()
        self.wake_cap_noted = False

    returned_answers: list = field(default_factory=list, repr=False)
    """Delegates' answers the `sessions` tool has returned as a call's
    result, held as ``(result, job, answer)`` until the run reports
    that call ended (see :meth:`take_returned`)."""

    _returned: threading.Lock = field(default_factory=threading.Lock, repr=False)
    """Guards ``returned_answers``: the tool adds to it on its worker
    thread while the turn takes from it on the loop."""

    def hold_returned(self, result: str, answers: list[tuple[Any, Any]]) -> None:
        """Hold ``answers`` (job, answer pairs) the `sessions` tool is
        returning as ``result``. They are not delivered yet: a run cut
        short can drop the result it was handed, and the model would
        never read an answer the transcript calls delivered."""
        with self._returned:
            self.returned_answers.extend(
                (result, job, answer) for job, answer in answers
            )

    def take_returned(self, result: str) -> list[tuple[Any, Any]]:
        """The answers held for a `sessions` call that ended with
        ``result``, no longer held. The run reporting the call's end is
        what says the model got its result. A loop may send the result
        on with delivered notes after it, so a held result is matched
        within the one reported."""
        with self._returned:
            taken = [(j, a) for r, j, a in self.returned_answers if r in result]
            self.returned_answers = [
                held for held in self.returned_answers if held[0] not in result
            ]
        return taken

    def drop_returned(self) -> None:
        """Forget the answers held for calls no run reported ending:
        their results were dropped with the run, and the answers are
        still unread."""
        with self._returned:
            self.returned_answers = []

    inbox: Inbox = field(default_factory=Inbox)
    """Messages queued while a turn runs, delivered to the model with
    its next tool result.

    A run is opaque: between the moment it starts and the moment it
    ends there is no seam a human's sentence can reach the model
    through except the text a tool call comes back with. The queue is
    the studio's half of that — POST /chat on a busy session fills it
    instead of refusing — and it lives on the session rather than on
    the toolkit because the toolkit is rebuilt on every model switch
    while the queue must not be.

    An open session's queue is the workspace's shared inbox
    (``ws.inbox()``), kept in the store outside every branch, so a
    message still waiting when the server stops is waiting when it
    starts again. A rewind unsends nothing.
    """

    call_table: Any = None
    """The calls the session's tools run (``nontainer.calltable``): what
    the agent's ``ws-ps`` lists and kills, and what the stop button
    kills. A call the person spoke over came back still running and
    runs on here; how it ended is a note in :attr:`inbox`."""

    report_watch: asyncio.Task | None = field(default=None, repr=False)
    """While the session is idle with calls it left running, the task
    that starts a turn when one of them reports (``turns``)."""

    unsaid_calls: set[str] = field(default_factory=set, repr=False)
    """Calls an edit or a restore unsaid (killed, as part of the
    conversation it rewound past): what they report is withdrawn, not
    delivered."""

    def reports(self) -> list[Note]:
        """The notes waiting in the inbox that the person did not send:
        the workspace reporting on the agent's calls (one that ended
        after it came back, one that was lost). They start a woken turn,
        as delegates' answers do. Reports on calls an edit unsaid are
        left out (:meth:`drop_unsaid_reports` withdraws them)."""
        return [
            note
            for note in self.inbox.pending()
            if note.kind != "principal" and not self._unsaid(note)
        ]

    def drop_unsaid_reports(self) -> set[str]:
        """Withdraw the waiting reports on calls an edit or a restore
        unsaid, so nothing delivers them; the ids of the calls they were
        about."""
        dropped: set[str] = set()
        if not self.unsaid_calls:
            return dropped
        for note in self.inbox.pending():
            match = _CALL_NOTE.match(note.id)
            if match is None or match.group(1) not in self.unsaid_calls:
                continue
            if self.inbox.withdraw(note.id):
                dropped.add(match.group(1))
        return dropped

    def _unsaid(self, note: Note) -> bool:
        match = _CALL_NOTE.match(note.id)
        return match is not None and match.group(1) in self.unsaid_calls

    def calls_running(self) -> bool:
        """Whether a call this session's tools started still runs."""
        table = self.call_table
        return table is not None and any(call.running for call in table.calls())

    log_path: Path | None = None
    """Durable transcript: the COMPACTED event stream, appended at
    each non-delta boundary; open() reloads the tail. Replay-vs-live
    needs no special casing — the event feed serves both from one
    cursor, and a merged delta replays exactly like a big one."""

    events: list[dict] = field(default_factory=list)
    """The transcript, server-side: user messages, streamed agent
    events, turn boundaries — each stamped with an immutable ``seq``
    (identity is the seq, NOT the list position: compaction and the
    memory window reshape the list). Subscribers replay from a seq
    cursor and then follow live — this is what makes background
    sessions work."""

    next_seq: int = 0
    """Monotonic event id; survives compaction/window drops (and, via
    the jsonl, restarts)."""

    flush_idx: int = field(default=0, repr=False)
    """Index of the first event not yet written to the jsonl. Deltas
    buffer in memory until the next non-delta event compacts + flushes
    them — disk only ever carries the compacted form."""

    _sink: threading.Lock = field(default_factory=threading.Lock, repr=False)
    """Guards the transcript's state (``events``, ``next_seq``,
    ``flush_idx``, ``_waiters``). A thread lock rather than an asyncio
    one: events arrive from any thread and any loop (a tool's worker
    thread, a delegate's loop), and an asyncio primitive belongs to the
    one loop that first used it."""

    _waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Future]] = field(
        default_factory=set, repr=False
    )
    """Followers waiting for the next event, each with the loop it waits
    on: a new event wakes each on its own loop."""

    async def emit(self, event: dict) -> None:
        self.publish(event)

    def publish(self, event: dict) -> None:
        """Add ``event`` to the transcript and wake its followers. Safe
        from any thread or loop; it doesn't block on any loop."""
        with self._sink:
            # ts: when it happened, in epoch seconds. The transcript
            # reads durations off it ("Thought for 12s"); a merged delta
            # run keeps its first chunk's.
            event = {**event, "seq": self.next_seq, "ts": round(time.time(), 3)}
            self.next_seq += 1
            self.events.append(event)
            # Delta chunks buffer; anything else is a boundary: compact
            # the buffered run and flush, so the log stays current to
            # within the live delta run (crash loses at most that).
            if event["type"] not in _DELTA_TYPES:
                self._compact_and_flush()
            waiters, self._waiters = self._waiters, set()
        for loop, waiter in waiters:
            _wake(loop, waiter)

    def snapshot(self) -> list[dict]:
        """The transcript as it stands, copied under the lock: what a
        reader iterates, since a publish from another thread may reshape
        ``events`` mid-iteration (compaction replaces the tail, the
        window trims the front). A shallow copy is enough: compaction
        replaces event dicts, never mutates them."""
        return self.snapshot_with_next()[0]

    def snapshot_with_next(self) -> tuple[list[dict], int]:
        """The snapshot, and the seq the next event will get, read
        together: a cursor read apart from its snapshot could pass an
        event published in between, which a poller resuming from it
        would never see."""
        with self._sink:
            return list(self.events), self.next_seq

    def _compact_and_flush(self) -> None:
        """Caller holds ``_sink``. Compact the unflushed tail,
        append it to the jsonl, then trim memory to the tail window
        (flushed events only — nothing is ever dropped before it's on
        disk)."""
        tail = _compact(self.events[self.flush_idx :])
        self.events[self.flush_idx :] = tail
        if self.log_path is not None:
            with self.log_path.open("a") as f:
                for e in tail:
                    f.write(json.dumps(e) + "\n")
        self.flush_idx = len(self.events)
        if len(self.events) > MAX_EVENTS:
            del self.events[: len(self.events) - MAX_EVENTS]
            self.flush_idx = len(self.events)

    async def follow(self, since: int):
        """Yield ``(seq, event)`` from seq ``since``, then live. Runs
        forever; the subscriber disconnecting is the exit path. The
        cursor is re-resolved against the list each step (bisect on
        seq) because compaction may reshape it between yields; a
        follower that was lagging INSIDE a delta run when its turn
        compacted skips the run's merged remainder — the price of
        first-seq merging, paid only by slow consumers mid-turn."""
        import bisect

        cursor = max(0, since)
        loop = asyncio.get_running_loop()
        while True:
            with self._sink:
                ready = bool(self.events) and self.events[-1]["seq"] >= cursor
                if not ready:
                    # registered under the lock, so an event published
                    # after the check can't miss it
                    waiter = (loop, loop.create_future())
                    self._waiters.add(waiter)
            if not ready:
                try:
                    await waiter[1]
                finally:
                    with self._sink:
                        self._waiters.discard(waiter)
                continue
            while True:
                with self._sink:
                    idx = bisect.bisect_left(
                        self.events, cursor, key=lambda e: e["seq"]
                    )
                    event = self.events[idx] if idx < len(self.events) else None
                if event is None:
                    break
                yield event["seq"], event
                cursor = event["seq"] + 1

    @property
    def busy(self) -> bool:
        return self.turn_lock.locked()

    def answered_delegates(self) -> list:
        """Delegate jobs with an answer this session has not read yet.

        A cancelled job is among them only when its cancel kept an
        earlier answer (``Job.answer_kept``): one that landed unread
        before the delegate was resumed, and that the run the cancel
        stopped was carrying. Otherwise cancelling means the answer is
        discarded when it arrives, so there is nothing to deliver and
        nothing to keep waiting for. An EXPIRED job is never among them:
        a delegate's branch is retained on an idle TTL, and a job whose
        branch was swept has had its answer dropped with it — asking for
        it raises. Both are the same rule, which is that this lists what
        a turn could actually deliver, so it is also what the rail's
        count means. Nor is one an edit unsaid: the conversation that
        exists now never asked for it.

        Read per ANSWER, not per delegate: a delegate given a second
        task (a resume) answers again under the same name, and the
        transcript showing its first answer says nothing about this
        one (see :meth:`_shows`)."""
        if self.delegates is None:
            return []
        done = [
            job
            for job in self.delegates.list()
            if _has_answer(job) and job.name not in self.undone_delegates
        ]
        unread = self._unshown(done)
        return [job for job in done if job.name in unread]

    def shows_answer(self, job: Any) -> bool:
        """Whether the transcript shows ``job``'s current answer."""
        return not self._unshown([job])

    def _unshown(self, jobs: list) -> set:
        """Names of those of ``jobs`` whose current answer the
        transcript does not show — the tail, then the whole log when
        the tail is full and cannot answer (as :meth:`undelivered`)."""
        shown = _deliveries(self.snapshot())
        missing = {job.name for job in jobs if not _shows(shown, job)}
        if missing and len(self.events) >= MAX_EVENTS and self.log_path is not None:
            shown = _deliveries(_read_log(self.log_path))
            missing = {
                job.name
                for job in jobs
                if job.name in missing and not _shows(shown, job)
            }
        return missing

    def delivered_delegates(self) -> set:
        """Job names whose answers the transcript still shows.

        Delivery is a fact of the TRANSCRIPT, not of memory. An edit
        rewinds the files, the agent's memory and the visible transcript
        together, so an answer whose `delegate` event went with them has
        not been delivered to the conversation that exists now, and the
        next turn has to carry it again — a flag set when it was first
        shown would say otherwise and lose it for good. Read through the
        truncate projection for the same reason every other reader of
        "what the transcript now says" does: the log is append-only, and
        a cut is an event rather than a deletion.
        """
        return self._delivered_in(self.snapshot())

    @staticmethod
    def _delivered_in(events: list) -> set:
        return {
            event["name"]
            for _, event in _visible(events)
            if event.get("type") == "delegate" and event.get("name")
        }

    def undelivered(self, names: Iterable[str]) -> set:
        """Those of ``names`` whose answers the transcript does not
        show.

        Memory holds the transcript's tail, ``MAX_EVENTS`` long, and a
        restart reloads only that much; a delivery older than the
        window is on disk and not in the list. So a name the tail does
        not show is checked against the whole log before it counts as
        undelivered, and only then: the log is read when the tail is
        full and a name is missing from it, which is the one case the
        tail cannot answer. A rewind still unsays a delivery either
        way, since the log is read through the same truncate projection.
        """
        missing = set(names) - self.delivered_delegates()
        if missing and len(self.events) >= MAX_EVENTS and self.log_path is not None:
            missing -= self._delivered_in(_read_log(self.log_path))
        return missing

    def take_delegate_answers(self) -> list:
        """Those answers, as ``(job name, Answer)``.

        Nothing is marked here: the caller emits a `delegate` event per
        answer, and that event IS the record of delivery. So a turn that
        dies between collecting and emitting delivers again next turn,
        rather than dropping an answer nobody ever read."""
        out = []
        for job in self.answered_delegates():
            try:
                answer = self.delegates.result(job.name)
            except (JobRunning, SessionsError):
                # Raced the landing, or the job was cancelled or its
                # branch swept between the listing and here (an expired
                # job raises `BranchExpired`, which is a `SessionsError`).
                # Skip it: an unfinished job belongs on a later turn, and
                # a cancelled one that kept no answer, or an expired one,
                # is never asked for again — neither is listed as
                # deliverable once its status says so.
                continue
            out.append((job.name, answer))
        return out


def _wake(loop: asyncio.AbstractEventLoop, waiter: asyncio.Future) -> None:
    """Resolve a follower's ``waiter`` on its own loop; a loop already
    closed has no follower left to wake."""

    def wake() -> None:
        if not waiter.done():
            waiter.set_result(None)

    try:
        loop.call_soon_threadsafe(wake)
    except RuntimeError:
        pass


def _load_events(log_path: Path | None) -> list[dict]:
    """Reload a prior run's transcript tail."""
    return _read_log(log_path)[-MAX_EVENTS:]


def _has_answer(job: Any) -> bool:
    """Whether ``job`` holds an answer a turn could deliver: it finished
    and its branch is still there, or a cancel kept an earlier answer."""
    if job.status == "cancelled":
        return job.answer_kept
    return job.status not in ("running", "expired")


def _deliveries(events: list) -> dict[str, list[tuple[Any, Any]]]:
    """``name -> [(started, ts), ...]`` for the `delegate` events the
    transcript shows: which answer each delivered, by the ``started``
    of the run that wrote it, and when it was written."""
    out: dict[str, list[tuple[Any, Any]]] = {}
    for _, event in _visible(events):
        if event.get("type") == "delegate" and event.get("name"):
            out.setdefault(event["name"], []).append(
                (event.get("started"), event.get("ts"))
            )
    return out


def _shows(shown: dict, job: Any) -> bool:
    """Whether ``shown`` (see :func:`_deliveries`) holds ``job``'s
    current answer.

    An answer is named by its delegate and the start of the run that
    wrote it. A delegate resumed with a second task keeps its name and
    starts a new run, so its first answer's event does not cover the
    second, which would otherwise never wake the session or reach it.
    An event written before events carried ``started`` covers whatever
    answer had landed by the time it was written."""
    for started, ts in shown.get(job.name, ()):
        if started is not None:
            if started == job.started:
                return True
        elif ts is None or job.finished is None or ts >= job.finished:
            return True
    return False


def _visible(events: list[dict]) -> list[tuple[int, dict]]:
    """The transcript PROJECTION: (seq, event) pairs with truncate
    events applied. An edit appends {type: 'truncate', to: seq}
    instead of mutating the log — it's append-only by design (SSE
    cursors, jsonl durability) — so anything reasoning about 'what
    the transcript now says' must look through this, not the raw
    list: a done event after a cut refers to a run that no longer
    exists in agent memory."""
    visible: list[tuple[int, dict]] = []
    for event in events:
        if event.get("type") == "truncate":
            to = event.get("to", 0)
            while visible and visible[-1][0] >= to:
                visible.pop()
        else:
            visible.append((event.get("seq", 0), event))
    return visible
