"""One session as the server holds it: its workspace, agent, transcript
and queues, the app db it serves, and what its transcript says has been
delivered.
"""

from __future__ import annotations

import asyncio
import bisect
import json
import logging
import sqlite3
import threading
import time
from array import array
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nontainer import Workspace
from nontainer.apps import AppRuntime
from nontainer.calltable import Call, note_parts
from nontainer.commons import Commons
from nontainer.errors import SessionIdError
from nontainer.inbox import Inbox, Note
from nontainer.shared_skills import SharedSkills

from .calls import CallContext
from .config import _delegate_wakes
from .wake_budget import ScheduledWakeBudget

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


def _compact(events: list[dict], cuts: dict[int, array] | None = None) -> list[dict]:
    """Merge contiguous same-type delta runs into single events. The
    merged event keeps the FIRST seq of its run (monotonicity for
    followers). Delta granularity is a wire concern; storing it 1:1
    inflated logs 10-40x — a reasoning turn is thousands of chunks.

    ``cuts``, when given, gets where each chunk of a merged run starts
    in the merged delta, keyed by the run's seq. ``events`` must then
    carry consecutive seqs (a transcript's unflushed tail does), so the
    run's chunk ``k`` is the one whose seq was the run's plus ``k``."""
    out: list[dict] = []
    starts: array | None = None  # the chunk starts of the run at out[-1]
    for e in events:
        t = e.get("type")
        if out and t in _DELTA_TYPES and out[-1].get("type") == t:
            run = out[-1]
            delta = run.get("delta", "")
            if cuts is not None and "seq" in run:
                if starts is None:
                    starts = cuts[run["seq"]] = array("L", [0])
                starts.append(len(delta))
            out[-1] = {**run, "delta": delta + e.get("delta", "")}
        else:
            out.append(e)
            starts = None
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

    running_call: tuple[str, float] | None = None
    """The tool call in flight, by name and when it started
    (``time.monotonic()``): what a stop waits on when it waits."""

    stop_watch: Any = None
    """The task interrupting the running call after a stop, until the
    turn ends (``turns.stop``)."""

    commons: Commons | None = None
    """Owns the snapshots borrowed by this workspace and its forks."""

    shared_skills: SharedSkills | None = None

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
    """This session's ``nontainer.sessions.Sessions``, the object the
    ``sessions`` tool was registered against. Built here rather than
    left to the adapter because the studio owns both ends of it: its
    jobs are rows in :attr:`call_table`, each answer comes back as a
    note in :attr:`inbox`, and closing the session has to join their
    workers."""

    in_turn: bool = False
    """Whether the holder of ``turn_lock`` is an agent turn.

    The lock is also taken as a RESERVATION — a publish holds it so
    that nothing lands between the tag it writes and the marker it
    appends — and the difference matters to a message that arrives
    meanwhile: a turn will read it at its next tool result, where a
    reservation has no delivery to make, so a message arriving then is
    refused rather than left queued for nobody.
    """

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

    scheduled_budget: ScheduledWakeBudget | None = None
    """Durable daily ceiling for automatic turns triggered by a schedule."""

    @property
    def shares_wake_allowance(self) -> bool:
        return self.scheduled_budget is None or self.scheduled_budget.shared

    schedule_only: bool = False
    """The clock opened this session. A request can make it resident."""
    turns_in_flight: int = 0
    """Turn tasks still unwinding, including post-turn titles."""
    summary_epoch: int = 0
    """Rewinds invalidate summary requests still reading the discarded turns."""
    schedule_users: int = 0
    """Schedule workers currently holding this workspace."""
    schedule_failures: int = 0
    schedule_retry_at: float = 0.0
    """Monotonic deadline for the next automatic schedule wake."""

    def human_spoke(self) -> None:
        """A message from the human: waking may start again, with a full
        budget."""
        self.wake_ok = True
        self.wakes_left = _delegate_wakes()
        self.wake_cap_noted = False
        self.schedule_failures = 0
        self.schedule_retry_at = 0.0

    returned_answers: list = field(default_factory=list, repr=False)
    """Collected answers held until a tool ends. The key is the
    dedicated tool's result or the enclosing terminal Call."""

    _returned: threading.Lock = field(default_factory=threading.Lock, repr=False)
    """Guards ``returned_answers``: the tool adds to it on its worker
    thread while the turn takes from it on the loop."""

    def hold_returned(self, result: str | Call, answers: list[Any]) -> None:
        """Hold collected answers until the run reports the call ended.
        A run cut short before then may have dropped the result."""
        with self._returned:
            self.returned_answers.extend((result, answer) for answer in answers)

    def take_returned(self, result: str | None) -> list[Any]:
        """The answers held for a `sessions` call that ended with
        ``result``, no longer held. A loop may send the result on with
        delivered notes after it, so a held result is matched within the
        one reported. For a terminal end (None), take the answers
        whose terminal calls finished. A pipe may consume every byte of
        output, and a stopped call may drop the answer entirely."""

        def landed(key: str | Call) -> bool:
            if isinstance(key, str):
                return result is not None and key in result
            if result is not None:
                return False
            try:
                row = self.call_table.get(key.id)
            except KeyError:
                # The terminal ended and its row was trimmed. The
                # collected Answer still identifies the delegate run.
                return True
            return row.state in ("done", "held")

        taken = []
        with self._returned:
            keep = []
            for key, answer in self.returned_answers:
                if landed(key):
                    taken.append(answer)
                else:
                    keep.append((key, answer))
            self.returned_answers = keep
        return taken

    def shows(self, answer: Any) -> bool:
        """Whether the visible transcript already shows ``answer``: a
        `delegate` event of its delegate, from the run that wrote it. A
        delegate given a second task answers again under its name from a
        new run, which an earlier answer's event does not cover. The
        in-memory tail answers first; when it is full and has no such
        event, so does the whole log."""
        started = (answer.provenance or {}).get("started")

        def shown(events: list[dict]) -> bool:
            return any(
                e.get("type") == "delegate"
                and e.get("name") == answer.branch
                and e.get("started") == started
                for _, e in _visible(events)
            )

        if shown(self.snapshot()):
            return True
        if len(self.events) >= MAX_EVENTS and self.log_path is not None:
            return shown(_read_log(self.log_path))
        return False

    def redeliver(self, cut: Iterable[tuple[str, Any]]) -> list[str]:
        """Queue again the answers ``cut`` names, which the conversation
        as it stands has not read; the names of the delegates queued.

        Each is a delegate's name and when the run that answered started
        (a `delegate` event's ``started``, nontainer's ``Call.started``),
        so a delegate that answered twice gets both answers back; with no
        start, its latest run stands for it.

        Two things unsay a delivery. An edit cuts the turn an answer
        reached, out of the files, the agent's memory and the visible
        transcript at once, while the inbox remembers the note as read.
        And a waited ask or a `sessions result` takes the answer's note
        back when the tool returns it, so a run cut short before the
        call's result landed drops an answer nobody read. Either way the
        next turn has to carry it, or the conversation is missing it for
        good. An answer whose ask was unsaid too is left alone, and so is
        one still waiting to be read."""
        table = self.call_table
        if table is None:
            return []
        runs: dict[str, list[Any]] = {}
        for call in table.calls():  # oldest first
            if call.child is not None:
                runs.setdefault(call.child, []).append(call)
        unsaid = {name for name, child in table.children().items() if child.unsaid}
        waiting = {note.call for note in self.inbox.pending()}
        rows: dict[str, Any] = {}
        for name, started in cut:
            mine = runs.get(name) or []
            if isinstance(started, (int, float)):
                row = next((r for r in mine if r.started == started), None)
            else:
                row = mine[-1] if mine else None
            if row is None or name in unsaid:
                continue
            if row.running or row.quiet or row.id in waiting:
                continue
            rows[row.id] = row
        queued = []
        for row in sorted(rows.values(), key=lambda r: r.started):
            try:
                output = table.output(row.id) if row.state == "done" else None
                text, label, extra = note_parts(row, output)
                self.inbox.put(
                    text, kind="mechanism", label=label, call=row.id, **extra
                )
            except Exception:  # noqa: BLE001 - the others still go back
                log.warning(
                    "%s: could not queue %s's answer again",
                    self.name,
                    row.child,
                    exc_info=True,
                )
                continue
            queued.append(row.child)
        return queued

    def requeue_returned(self) -> list[str]:
        """Queue again the answers held for calls no run reported
        ending, no longer held: the model never read them
        (:meth:`redeliver`). One the transcript already shows, as a
        `sessions result` that read again an answer an earlier turn was
        given, is not new to the conversation and stays read."""
        with self._returned:
            held = [answer for _, answer in self.returned_answers]
            self.returned_answers = []
        owed = [
            (answer.branch, (answer.provenance or {}).get("started"))
            for answer in held
            if not self.shows(answer)
        ]
        return self.redeliver(owed) if owed else []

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
    """The session's call table (``store.calls(session)``): the calls
    its tools run and its delegates' runs, one row each. It is what the
    agent's ``ws-ps`` lists and kills, what a stop and an edit cancel,
    and where each delegate's record (its pin, its fork point) is kept.
    A call the person spoke over came back still running and runs on
    here; how it ended, like a delegate's answer, is a note in
    :attr:`inbox`."""

    report_watch: asyncio.Task | None = field(default=None, repr=False)
    """While the session is idle with calls or delegates it left
    running, the task that starts a turn when one of them reports
    (``turns``)."""

    def reports(self) -> list[Note]:
        """The notes waiting in the inbox that the person did not send:
        delegates' answers, and the workspace reporting on the agent's
        calls (one that ended after it came back, one that was lost).
        They start a woken turn."""
        return [
            note
            for note in self.inbox.pending()
            if note.kind != "principal" and not note.passive
        ]

    def answers(self) -> list[Note]:
        """Those of :meth:`reports` that carry a delegate's answer."""
        return [note for note in self.reports() if note.answer is not None]

    def calls_running(self) -> bool:
        """Whether a call or a delegate this session started still runs,
        or has ended and has yet to report: a delegate's run is recorded
        as ended a moment before the note with its answer is put
        (``Call.noted``).

        Reconciles the table first: a row whose process died (a server
        stopped mid-call) reads running until a reconcile marks it lost
        and puts the note saying so."""
        table = self.call_table
        if table is None:
            return False
        table.reconcile()
        return any(
            call.running
            or (call.child is not None and not call.noted and not call.quiet)
            for call in table.calls()
        )

    def background(self) -> list[Any]:
        """The calls running on in the background, oldest first: each one
        the person spoke over, which came back to the agent while it ran
        and whose end the agent hears in a note. A delegate's run is not
        one of them; the delegate strip shows those."""
        table = self.call_table
        if table is None:
            return []
        return [
            call
            for call in table.calls()
            if call.running and call.detached and call.child is None
        ]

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

    _cuts: dict[int, array] = field(default_factory=dict, repr=False)
    """Where each chunk of a merged delta run starts in its delta, keyed
    by the run's seq, for the runs still in ``events``. A reader whose
    cursor is inside a run that merged after it read part of it (a
    follower a chunk behind when the run's boundary arrived, or a page
    resubscribing from where its stream dropped mid-reply) is handed the
    rest of the run from these. Without them it skips to the event after
    the run, and the reply it shows stays cut short for good."""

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

    def read_from(self, since: int) -> tuple[list[dict], int]:
        """The events from seq ``since`` on, and the seq the next event
        will get, read together (see :meth:`snapshot_with_next`). When
        ``since`` is inside a delta run that has merged, the first event
        is the rest of that run (see :meth:`_rest`)."""
        with self._sink:
            rest, idx = self._rest(since)
            events = self.events[idx:]
            if rest is not None:
                events.insert(0, rest)
            return events, self.next_seq

    def _rest(self, cursor: int) -> tuple[dict | None, int]:
        """Caller holds ``_sink``. Where a reader at seq ``cursor``
        picks up: the rest of a merged delta run the cursor is inside,
        or ``None``, and the index of the first event after that.

        A run merges at its boundary under its first chunk's seq. A
        reader that had part of it before then holds a cursor past that
        seq but short of the event after the run, and gets the rest of
        the run as one delta, under the seq of the run's last chunk."""
        idx = bisect.bisect_left(self.events, cursor, key=lambda e: e["seq"])
        if idx:
            run = self.events[idx - 1]
            starts = self._cuts.get(run["seq"])
            # the chunk the cursor names; at least 1, since the run's own
            # seq is below the cursor
            k = cursor - run["seq"]
            if starts is not None and k < len(starts):
                rest = {
                    **run,
                    "seq": self._last_seq(run),
                    "delta": run["delta"][starts[k] :],
                }
                return rest, idx
        return None, idx

    def _last_seq(self, event: dict) -> int:
        """Caller holds ``_sink``. The last seq ``event`` covers: its
        last chunk's, for a run merged in memory; its own otherwise.
        What a follower hands it out under, so a reader that has the
        whole run resumes after the run, where a cursor inside it would
        be taken for a reader that had only its first chunk."""
        starts = self._cuts.get(event["seq"])
        return event["seq"] + len(starts) - 1 if starts else event["seq"]

    def _compact_and_flush(self) -> None:
        """Caller holds ``_sink``. Compact the unflushed tail,
        append it to the jsonl, then trim memory to the tail window
        (flushed events only — nothing is ever dropped before it's on
        disk)."""
        tail = _compact(self.events[self.flush_idx :], self._cuts)
        self.events[self.flush_idx :] = tail
        if self.log_path is not None:
            with self.log_path.open("a") as f:
                for e in tail:
                    f.write(json.dumps(e) + "\n")
        self.flush_idx = len(self.events)
        if len(self.events) > MAX_EVENTS:
            del self.events[: len(self.events) - MAX_EVENTS]
            self.flush_idx = len(self.events)
            # runs merge in seq order, so the ones the window dropped
            # are the oldest cuts
            if self._cuts:
                first = self.events[0]["seq"]
                while self._cuts and next(iter(self._cuts)) < first:
                    del self._cuts[next(iter(self._cuts))]

    async def follow(self, since: int):
        """Yield ``(seq, event)`` from seq ``since``, then live. Runs
        forever; the subscriber disconnecting is the exit path. The
        cursor is re-resolved against the list each step (bisect on
        seq) because compaction may reshape it between yields. A run
        merged in memory is handed out under its last chunk's seq (see
        :meth:`_last_seq`), and a follower that had part of a run when
        it merged gets the rest of it next (see :meth:`_rest`)."""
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
                    event, idx = self._rest(cursor)
                    if event is None and idx < len(self.events):
                        event = self.events[idx]
                    seq = None if event is None else self._last_seq(event)
                if event is None:
                    break
                yield seq, event
                cursor = seq + 1

    @property
    def busy(self) -> bool:
        return self.turn_lock.locked()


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
