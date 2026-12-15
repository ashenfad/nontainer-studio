"""How a turn runs: the driver's turn events turned into transcript
events, the chain of turns a message and its queue lead to, resuming a
run that hit a provider error, keeping a cut run in the agent's memory,
and waking a session whose delegates have answered or whose calls,
left running, have ended.

The loop itself is the session's driver (``drivers.py``); nothing here
knows which loop it is.

Decoupled from any request: a turn is a server-side task, and the
routes in ``server.py`` only start one.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from nontainer.adapters.render import artifact_kind, parse_artifacts_note
from nontainer.inbox import Note, render
from nontainer.turns import (
    Compacted,
    Delivered,
    DeliveredNote,
    RunEnded,
    RunStarted,
    TextDelta,
    ThinkingDelta,
    ToolEnded,
    ToolStarted,
    TurnEvent,
    Usage,
)
from nontainer.wswatch import watch_opening

from . import curator, delegates, memory
from .config import _delegate_wakes, shared_skill_catalog, tasks_enabled
from .drivers import STOPPED_BY_USER
from .titles import TitleSource

log = logging.getLogger(__name__)

STOPPED_AT_SHUTDOWN = "the studio shut down while this turn was running"
"""Why a turn ended when nothing in it went wrong.

The human sees the turn stop mid-sentence and needs the reason to be
the studio rather than the model, on a delegate's transcript as on any
other session's.
"""


RESUME_BACKOFFS: tuple[float, ...] = (5.0, 30.0, 60.0)
"""Seconds a turn waits before each resume of a run that ended in a
provider error, one entry per resume it gets.

The model call has already retried the failure with its own backoff by
the time the run gives up, so what is left is an outage measured in
seconds to minutes rather than a blip. One resume after five seconds
caught some and missed others: a provider that stalled for two minutes
stalled again on a resume five seconds later, and the turn ended with
the human asked to type "go on" to a provider that was fine again
by then. The waits grow so a later resume lands after the outage
rather than inside it. A stop pressed during any wait is honored and
the run is not resumed.
"""


INTERRUPT_EVERY = 0.25
"""Seconds between interrupts of the call a stop is waiting on. The
first can miss a call that has not reached its sandbox yet; a later
one stops it once it gets there."""

STOP_NOTICE_AFTER = 2.0
"""Seconds a stop waits on a running call before the transcript says
what it is waiting on. An interrupted call stops well inside this; one
that does not (a single long blocking call, or a tool that runs outside
the sandbox) would otherwise leave the human looking at a stop that
did nothing."""


async def stop(session: Any) -> None:
    """Stop the running turn and what it set going.

    The driver cancels the run, saying which delegates go with it, and
    then the turn's scope is closed (``CallTable.cancel(scopes=)``): the
    calls and delegates the turn started stop, and a tool call already
    on its way when the stop came starts nothing. The turn closes its
    own scope as it ends cancelled; closing it here as well stops a call
    the run is waiting on, which would otherwise hold the run open until
    it finished. Calls and delegates an earlier turn left going are in
    other scopes, and go on.

    The run is cancelled before its scope is closed: a killed call
    returns at once, and a run not yet cancelled would read its result
    and go on to its next step, ending as though nobody stopped it."""
    run_id = session.run_id
    turn = session.ws.turns.current
    scope = turn.scope if turn is not None else None
    stopping = await asyncio.to_thread(_scope_delegates, session, scope)
    reason = STOPPED_BY_USER
    if stopping:
        reason += f", and with it {_naming(stopping)}"
        await session.emit({"type": "notice", "text": f"stopping {_naming(stopping)}"})
    await session.driver.cancel(run_id, reason)
    await asyncio.to_thread(_close_scope, session, scope)
    await asyncio.to_thread(_cancel_tasks, session, scope)
    task = session.turn_task
    watch = session.stop_watch
    if task is not None and not task.done() and (watch is None or watch.done()):
        session.stop_watch = asyncio.create_task(
            _interrupt_until_done(session, task, run_id, scope)
        )


def _scope_calls(session: Any, scope: str | None) -> list[Any]:
    """The rows of ``session``'s call table that turn attempt ``scope``
    started: its calls and its delegates' runs."""
    table = session.call_table
    if table is None or scope is None:
        return []
    try:
        return [call for call in table.calls() if call.scope == scope]
    except Exception:  # noqa: BLE001 - a table that can't be read stops nothing
        log.info("calls: %s's call table could not be read", session.name)
        return []


def _scope_delegates(session: Any, scope: str | None) -> list[str]:
    """The delegates turn attempt ``scope`` asked for that are still at
    work, sorted: what its stop takes with it."""
    return sorted(
        {c.child for c in _scope_calls(session, scope) if c.child and c.running}
    )


def _close_scope(session: Any, scope: str | None) -> None:
    """Close turn attempt ``scope``: its running calls and delegates are
    killed, and a call starting in it later runs nothing."""
    table = session.call_table
    if table is None or scope is None:
        return
    try:
        table.cancel(scopes=[scope])
    except Exception as e:  # noqa: BLE001 - the turn's own end closes it too
        log.info("calls: %s's turn could not be stopped (%s)", session.name, e)


def _cancel_tasks(session: Any, scope: str | None) -> None:
    """Stop the helpers ``session``'s agent-defined tasks have running,
    in its world and in the forks the turn's calls run on: the call a
    stop is waiting on may be waiting on one, and a helper runs outside
    the sandbox a kill interrupts. On the agex loop the session's cancel
    stops its own world's; for the rest this is the only way."""
    if not tasks_enabled():
        return
    from agex import cancel_tasks

    forks = {call.fork for call in _scope_calls(session, scope) if call.fork}
    cancel_tasks(session.ws, forks=forks)


def stop_background(session: Any, call_id: str) -> bool:
    """Stop ``session``'s background call ``call_id``
    (:meth:`~nontainer_studio.session.Session.background`) at the
    person's word: it is killed, so a change it was making lands
    nothing, and the note telling the agent how it ended says it was
    stopped. The helpers its agent-defined tasks run on its fork stop
    too, as a turn's stop stops its calls' helpers: a kill interrupts
    the sandbox, and they run outside it. False when the call ended, or
    began to land its change, first; ``KeyError`` when no call of the
    session's runs in the background as ``call_id``."""
    table = session.call_table
    if table is None:
        raise KeyError(call_id)
    call = table.get(call_id)
    if not call.detached or call.child is not None:
        raise KeyError(call_id)
    if not call.running or not table.kill(call_id):
        return False
    if call.fork and tasks_enabled():
        from agex import cancel_tasks

        cancel_tasks(session.ws, forks={call.fork})
    return True


def _naming(delegates: list[str]) -> str:
    """``its delegate `a``` or ``its delegates `a` and `b```."""
    names = [f"`{name.rsplit('.', 1)[-1]}`" for name in delegates]
    if len(names) == 1:
        return f"its delegate {names[0]}"
    return f"its delegates {', '.join(names[:-1])} and {names[-1]}"


async def _interrupt_until_done(
    session: Any, task: asyncio.Task, run_id: str | None, scope: str | None
) -> None:
    """Interrupt while the stopped run is the session's, which it is
    until its turn's `done`. The task goes on after that (naming the
    session, waking it), and a next turn may already be running by
    then: its calls are not the ones stopped.

    The session's runtime stops a call running in place. One running
    on a fork stopped as the stop closed its scope, and a call that
    reaches the closed scope later runs nothing, so the scope needs no
    closing again here."""
    stopped = time.monotonic()
    told = False
    while session.run_id == run_id and not task.done():
        session.ws.runtime.interrupt()
        await asyncio.to_thread(_cancel_tasks, session, scope)
        call = session.running_call
        if (
            call is not None
            and not told
            and time.monotonic() - stopped >= STOP_NOTICE_AFTER
        ):
            name, since = call
            took = int(time.monotonic() - since)
            await session.emit(
                {
                    "type": "notice",
                    "text": f"stopping after the running call finishes "
                    f"({name}, {took}s so far)",
                }
            )
            told = True
        await asyncio.wait({task}, timeout=INTERRUPT_EVERY)


def _gave_up(failures: int, last: str) -> str:
    """What a turn that ran out of resumes says, to the human (the
    error event) and to the model (the kept run's closing note).

    A bare provider string ("The operation was aborted") names no
    cause, and agents reading it blamed whatever was nearest, the
    delegates that had just answered. This one says it was the
    provider, that the work is kept, and what continues it."""
    times = "once" if failures == 1 else f"{failures} times in a row"
    return (
        f"the model provider failed {times} (last: {last}). Everything up "
        "to here is kept; send a message to continue."
    )


def _short(value: Any, limit: int = 2_000) -> str:
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else text[:limit] + " …[truncated]"


def _short_middle(value: Any, limit: int = 2_000) -> str:
    """Cap by cutting the MIDDLE — for tracebacks, where the last line
    (the exception) is the one that matters."""
    text = value if isinstance(value, str) else repr(value)
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    return text[:head] + "\n…[truncated]…\n" + text[-tail:]


def _tool_args(args: Any) -> Any:
    """Structured args when possible (the client renders tool calls
    per-type: highlighted code, file diffs, terminal commands), a
    capped string otherwise. Values are capped generously — file
    contents ARE the rendering."""
    if isinstance(args, dict):
        shaped = {
            k: _short(v, 16_000) if isinstance(v, str) else v for k, v in args.items()
        }
        try:
            json.dumps(shaped)
            return shaped
        except (TypeError, ValueError):
            pass
    return _short(args if args is not None else "")


def _delegate_name(note: "Note | DeliveredNote") -> str:
    """The delegate a note carrying its answer is about: the answer's
    branch, or the child its label names."""
    branch = note.answer.branch if note.answer is not None else None
    return branch or note.label.removeprefix("delegate ").strip()


def _delivery_event(note: DeliveredNote) -> dict:
    """The transcript event for a note the model has just read.

    A delegate's answer read mid-turn is the SAME fact as one a woken
    turn opens with, so it is the same `delegate` event. A report on a
    call is a `report`. Everything else is the person this session
    works for, speaking mid-turn — an `interject`, which carries no
    `head` because there is no pre-turn commit to rewind to: the turn it
    landed in began before it was said, so an edit cannot start from
    here.
    """
    if note.answer is not None:
        return delegates.answer_event(_delegate_name(note), note.answer)
    if note.kind != "principal":
        return report_event(note)
    return {"type": "interject", "id": note.id, "text": note.text}


def report_event(note: "Note | DeliveredNote") -> dict:
    """The transcript event for a note the person did not send: the
    workspace reporting on the agent's own calls (``label`` ``ws-ps``: a
    call that ended after it came back still running, or one that was
    lost), or an event from outside the session, labelled with its
    source. Not an `interject`, which is the person speaking. ``images``
    counts the images the note carried, where it says (a note delivered
    on a tool result doesn't)."""
    return {
        "type": "report",
        "id": note.id,
        "label": note.label,
        "text": note.text,
        "images": len(getattr(note, "images", ())),
    }


def _client_events(ev: TurnEvent) -> list[dict]:
    """The transcript events for one turn event. ``RunStarted`` and
    ``RunEnded`` are the turn's own business (see ``_follow_run``)."""
    if isinstance(ev, TextDelta):
        return [{"type": "text", "delta": ev.text}]
    if isinstance(ev, ThinkingDelta):
        return [{"type": "thinking", "delta": ev.text}]
    if isinstance(ev, ToolStarted):
        return [
            {
                "type": "tool_start",
                "name": ev.name,
                "call_id": ev.call_id or None,
                "args": _tool_args(ev.args),
            }
        ]
    if isinstance(ev, ToolEnded):
        events: list[dict] = [
            {
                "type": "tool_end",
                "name": ev.name,
                "call_id": ev.call_id or None,
                "is_error": ev.is_error,
                "result": _short(ev.result),
            }
        ]
        # First-class artifact events: parse the RAW (uncapped) result —
        # the `[ui artifacts: ...]` note rides at the string's tail, so a
        # long tool result would truncate it away if we parsed _short().
        # The note stays inside tool_end.result (the model-facing
        # affordance); these events are additive, and the client dedupes
        # by path against its legacy note-regex fallback.
        for name, path in parse_artifacts_note(ev.result):
            events.append(
                {
                    "type": "artifact",
                    "name": name,
                    "path": path,
                    "kind": artifact_kind(path),
                }
            )
        return events
    if isinstance(ev, Delivered):
        # A message queued mid-turn rides out on the tool result that
        # delivered it, and the transcript shows it as its own event,
        # in the slot it arrived in, before that result.
        return [_delivery_event(note) for note in ev.notes]
    if isinstance(ev, Compacted):
        return [
            {
                "type": "compaction",
                "turns": ev.runs,
                "summary": ev.summary,
                "tokens_before": ev.tokens_before,
                "tokens_after": ev.tokens_after,
            }
        ]
    if isinstance(ev, Usage):
        # context-usage telemetry for the UI (one per model call; the
        # frontend keeps only the latest)
        return [
            {
                "type": "usage",
                "input_tokens": ev.input_tokens,
                "cached_tokens": ev.cached_tokens,
            }
        ]
    return []


def _settle_inbox(session: Any) -> None:
    """Close the delivery of notes this turn already handed the model.

    A loop may settle nothing on a cancelled or errored run (agno runs
    no post hook for one) — and ``_keep_aborted_run``
    keeps the run's messages in the agent's memory, which means the
    model DID read whatever rode out with them. Left unsettled, the
    next turn's pre hook would put those notes back in the queue and
    say them all over again.
    """
    session.inbox.settle()


def _keep_aborted_run(session: Any, run_id: str | None, note: str) -> None:
    """Keep a run that errored or was cancelled in the agent's memory,
    closed with ``note`` as the reason it ended early.

    A loop's history can leave such a run out (agno's does), so without
    this the model forgets a turn whose files are still in the
    workspace. The work up to the cut is real: the driver keeps the run,
    closed with a note saying the turn was cut short.

    Best-effort. It runs on every way a turn can fail, including the
    ones where the turn handler is already unwinding, so a failure here
    is logged and swallowed: losing the note costs the model some
    memory, while raising would cost the transcript its `done`.
    """
    try:
        session.driver.keep(run_id, note)
    except Exception:
        log.warning(
            "could not keep aborted run %s of session %s",
            run_id,
            session.name,
            exc_info=True,
        )


def _warm(session: Any) -> None:
    """Start the session's worker, or boot its guest on a dud rung,
    while the model reads the prompt.

    nontainer starts either on the first execution, so without this
    the first tool call of a session pays for it: about a second and a
    half on dud-vm, a few milliseconds for a process worker. A turn
    starts it on a worker thread instead, where the model call hides
    it, and a session opened only to be read never starts one.

    Best-effort, so a failure is only logged. A failed start leaves
    nothing behind, and the first execution tries again and reports
    whatever it meets.

    The turn does not wait for it. A turn with no tool call can end
    mid-boot, and the session can then be deleted or the server shut
    down while the warm still runs. That is safe: the executor holds
    one lock across the whole start and across its close, and the
    workspace closes its executor before its store. So a close waits
    for a start in flight and then parks what it started, and a warm
    that arrives after the close does nothing. Waiting here instead
    would keep the session busy until a cold boot finished.
    """
    try:
        session.ws.runtime.warm()
    except Exception:
        log.debug("could not warm session %s", session.name, exc_info=True)


class _RunState:
    """What one turn's stream has revealed so far: the run id, and
    whether the run was cancelled or ended in a provider error.

    Held outside the loop that fills it, so an exception out of the
    loop leaves behind the run id the abort path needs."""

    def __init__(self) -> None:
        self.run_id: str | None = None
        self.cancelled = False
        # why the run was stopped, as its ending said
        self.stopped_why: str | None = None
        self.errored: str | None = None
        self.tool_calls = 0


class _RunFailed(Exception):
    """A run that ended ``failed``: anything but a provider error the
    turn may resume from. Raised so the turn ends the way it does on
    any exception out of the run."""


async def _follow_run(
    session: Any, stream: AsyncIterator[TurnEvent], state: _RunState
) -> None:
    """Stream one run's turn events into the session's transcript.

    Records the run id on the session as soon as the stream reveals it
    — the handle the stop button cancels by. An interrupted run (a
    provider error) is recorded in ``state`` and not emitted: whether
    it becomes the turn's `error` is the turn's decision, made once it
    knows whether the run resumed. A failed one raises
    :class:`_RunFailed`.
    """
    session.running_call = None
    try:
        async for ev in stream:
            if isinstance(ev, ToolStarted):
                state.tool_calls += 1
                session.running_call = (ev.name, time.monotonic())
            elif isinstance(ev, ToolEnded):
                session.running_call = None
            if isinstance(ev, ToolEnded) and ev.name in ("sessions", "terminal"):
                # An answer the call returned shows in the transcript once
                # the run reports the call ended, with its result in the run;
                # one read again (`sessions result`) already shows.
                result = ev.result if ev.name == "sessions" else None
                for answer in session.take_returned(result):
                    if not session.shows(answer):
                        await session.emit(
                            delegates.answer_event(answer.branch, answer)
                        )
            if isinstance(ev, RunStarted):
                state.run_id = ev.run_id
                session.run_id = ev.run_id
            elif isinstance(ev, RunEnded):
                if ev.status == "cancelled":
                    state.cancelled = True
                    state.stopped_why = ev.message
                    await session.emit({"type": "notice", "text": "turn stopped"})
                elif ev.status == "interrupted":
                    state.errored = ev.message or "provider error"
                elif ev.status == "failed":
                    raise _RunFailed(ev.message or "the run failed")
            else:
                for payload in _client_events(ev):
                    await session.emit(payload)
    finally:
        # an answer a call returned whose end the run never reported
        # was never read: the next turn carries it
        session.requeue_returned()


async def _stopped_while_waiting(
    session: Any, run_id: str | None, seconds: float
) -> bool:
    """Wait ``seconds``; True as soon as a stop reaches ``run_id``.

    The stop button cancels by run id through the driver, which records
    the intent even for a run that is not running at the moment.
    Reading that record is how a stop pressed between a failure and its
    resume is seen at all."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        if run_id is not None and await session.driver.is_cancelled(run_id):
            return True
        left = deadline - loop.time()
        if left <= 0:
            return False
        await asyncio.sleep(min(0.1, left))


async def _run_turn(session: Any, message: str | None, registry: Any = None) -> None:
    """The human's message, and every turn it leads to, as one
    server-side task DECOUPLED from any HTTP request: events land in
    the session's buffer, subscribers follow from a cursor.
    Disconnects, reloads, and session switches never abort work.
    Caller holds the turn lock; released here.

    Usually that is one turn. A message queued while this one ran rides
    out with the agent's next tool result — but a run can end without
    making another tool call, and then the queue is still full with
    nobody to hand it to. So the lock is held across the chain: what is
    still queued when a turn finishes normally starts the next turn, as
    an ordinary message of the human's, until the queue is empty.

    Delegates' answers ride the same chain, and so do reports on calls
    the agent left running (``Session.reports``). One that landed after
    the turn's last tool call has no tool result to ride out on, so
    once the queue is empty, what is waiting starts a woken turn when
    ``Registry.may_wake`` allows it. ``message`` None starts the chain
    with what is waiting: that is how an idle session is woken (see
    ``_wake_on_reports``).

    ``registry`` is passed so the turn can wake, listen for reports
    and name the session when it ends. Without one the turn runs
    exactly as before and does none of that — every caller that has a
    registry passes it."""
    # What the lock is held FOR, which is what decides whether a
    # message arriving now is queued or refused.
    session.in_turn = True
    session.turns_in_flight += 1
    asyncio.get_running_loop().run_in_executor(None, _warm, session)
    from_queue: list[str] = []
    reports: list[Note] = []
    try:
        if message is not None:
            reports = _take_reports(session)
        while True:
            scheduled_attempt = None
            deferred_attempt = None
            if message is None:
                # Give held notes their own delivery lease, independent of
                # the driver's tool-result attempt and any in-place resume.
                attempt, scheduled = session.inbox._claim(held_only=True)
                message, from_queue, reports = _take_waiting(
                    session, include_held=False
                )
                # An ordinary answer may still wake the session. Keep the
                # pending schedule under lease through the driver's own
                # opening read so it cannot consume deferred work.
                budget = session.scheduled_budget
                if (
                    message is None
                    and budget is not None
                    and budget.retry_at() is not None
                    and any(n.origin for n in scheduled)
                ):
                    deferred_attempt, scheduled = attempt, []
                # A report may have disappeared since the wake decision.
                # Passive notes must never become the reason for a turn.
                if (
                    scheduled
                    and message is None
                    and not reports
                    and all(note.passive for note in scheduled)
                ):
                    session.inbox._requeue(attempt=attempt)
                    break
                reports.extend(scheduled)
                if message is None and any(note.origin for note in scheduled):
                    scheduled_attempt = attempt
                elif scheduled:
                    session.inbox.settle(attempt=attempt)
            # Watch notes can accompany a turn, never cause one. Bind the
            # same changes to the prompt and the driver's successful commit.
            opening = (
                watch_opening(session.ws)
                if message is not None or reports
                else nullcontext([])
            )
            try:
                with opening as changes:
                    ran = await _one_turn(
                        session,
                        message,
                        registry,
                        from_queue,
                        [*reports, *changes],
                        scheduled_attempt=scheduled_attempt,
                    )
            finally:
                if deferred_attempt is not None:
                    session.inbox._requeue(attempt=deferred_attempt)
            if ran is False:
                if session.schedule_retry_at:
                    if any(
                        note.kind == "principal" for note in session.inbox.pending()
                    ):
                        session.human_spoke()
                        message, from_queue, reports = None, [], []
                        continue
                else:
                    # A stop, human turn failure, or exhausted schedule
                    # retry budget leaves pending notes for the next message.
                    session.wake_ok = False
                break
            said = any(note.kind == "principal" for note in session.inbox.pending())
            if not said and (
                ran is None or registry is None or not registry.may_wake(session)
            ):
                break
            message, from_queue, reports = None, [], []
    finally:
        source = TitleSource.capture(session) if registry is not None else None
        session.in_turn = False
        session.turn_lock.release()
        try:
            # An answer that landed after the chain's last look but before
            # the lock came free was passed over: the session was busy when
            # it arrived. This is the look after, so none waits for the
            # human for want of an idle moment.
            if registry is not None:
                await _maybe_wake(session, registry)
                # A call or a delegate this turn left running reports by a
                # note nothing here is told of, so something listens for it.
                watch_reports(session, registry)
            # And after that, the session's own name, read off the
            # transcript this turn just extended. It is a second model run,
            # so it happens where it can cost nothing: the turn is over,
            # the lock is released, and the next turn may start on top of
            # it — a failure logs and leaves the name the session had.
            if registry is not None and not (
                session.name == curator.HOME and registry.is_memory(session.name)
            ):
                await _name_the_session(session, registry, source)
        finally:
            session.turns_in_flight -= 1


#: How soon to look again at a session a reservation holds, in seconds.
RESERVED_RETRY = 0.5

# Scheduled wakes are fresh turns, after any in-place provider resumes end.
# The third consecutive failure stops automatic wakes until the person speaks.
SCHEDULE_RETRY_DELAYS = (60.0, 300.0)


SCHEDULE_WAKE_MESSAGE = (
    "[Studio opened this turn because the scheduled notes above arrived. "
    "Use their sources and your conversation to decide what needs action.]"
)


REPORTS_POLL = 5.0
"""Seconds between looks, while a session waits for its calls to report,
at whether any of them still runs: a call killed from elsewhere may end
without a report."""


def watch_reports(session: Any, registry: Any) -> None:
    """Listen for reports on ``session``'s calls and delegates once it
    is idle, unless something already does: a call or a delegate it left
    running reports later, and one that ended as the turn did may report
    a moment after. Not for a delegate: its runner drives its turns."""
    if session.call_table is None or registry.is_delegate(session.name):
        return
    watch = session.report_watch
    if watch is not None and not watch.done():
        return
    session.report_watch = asyncio.create_task(_wake_on_reports(session, registry))


async def _wake_on_reports(session: Any, registry: Any) -> None:
    """Start a woken turn on ``session`` when a call or a delegate it
    left running reports how it ended (a note in its inbox: a call's
    end, a delegate's answer), if it is idle then.

    Ends when a turn starts, here or for any other reason (that turn
    reads the report, or listens again when it ends), when a report
    waits that may not wake the session (it waits for the person's next
    message instead), and when nothing of the session's runs or owes a
    report any more. Reading the call table reconciles it, which is
    what finds a lost call (one whose process died) and puts the note
    about it, so reports are looked for again after each read. A
    reservation holding the session (a publish, a restore) is waited
    out."""
    try:
        while True:
            if session.in_turn:
                return
            if session.turn_lock.locked():
                await asyncio.sleep(RESERVED_RETRY)
                continue
            if session.reports():
                delay = session.schedule_retry_at - time.monotonic()
                if session.wake_ok and delay > 0 and registry.may_wake(session):
                    await asyncio.sleep(min(delay, REPORTS_POLL))
                    continue
                if await _maybe_wake(session, registry) or session.in_turn:
                    return
                if not session.turn_lock.locked():
                    return  # it may not wake: the report waits for the person
                continue
            if not await asyncio.to_thread(session.calls_running):
                if session.reports():
                    continue
                return
            if session.inbox.pending():
                # Something the person sent waits, which a turn will
                # take; not a report, so look again later rather than
                # at once.
                await asyncio.sleep(REPORTS_POLL)
            else:
                await session.inbox.await_pending(timeout=REPORTS_POLL)
    except Exception:
        log.warning("listening for %s's calls failed", session.name, exc_info=True)


async def _maybe_wake(session: Any, registry: Any) -> bool:
    """Start a woken turn on ``session`` if it is idle and may be woken;
    True when one started."""
    if registry.stopping or session.in_turn or session.turn_lock.locked():
        return False
    if not registry.may_wake(session):
        budget = session.scheduled_budget
        if (
            budget is not None
            and session.wake_ok
            and registry.defer_scheduled_wake
            and (not budget.shared or session.wakes_left > 0)
        ):
            ready = budget.retry_at()
            if ready and any(n.hold and n.origin for n in session.reports()):
                if registry.defer_scheduled_wake(session.name, ready):
                    when = datetime.fromtimestamp(ready, UTC).isoformat(
                        timespec="seconds"
                    )
                    await session.emit(
                        {
                            "type": "notice",
                            "text": f"Scheduled wake budget spent. Next eligible at {when}.",
                        }
                    )
                return False
        await _note_spent_wakes(session, registry)
        return False
    if session.schedule_retry_at > time.monotonic():
        return False
    if not session.turn_lock.acquire(blocking=False):
        return False
    if registry.get(session.name) is not session:
        session.turn_lock.release()
        return False
    session.schedule_retry_at = 0.0
    session.in_turn = True
    session.turn_task = asyncio.create_task(_run_turn(session, None, registry))
    return True


async def _note_spent_wakes(session: Any, registry: Any) -> None:
    """Tell the human, once, that answers or reports are waiting for
    them because the session has been woken as often as it may be
    without them. Not when waking is off: then waiting for the human is
    the setting, not a budget running out."""
    if (
        _delegate_wakes() == 0
        or session.wake_cap_noted
        or not session.wake_ok
        or session.wakes_left > 0
        or registry.is_delegate(session.name)
    ):
        return
    answered = bool(session.answers())
    if answered:
        text = (
            "Delegates have answered, but their answers have already "
            "started as many turns as they may since your last message. "
            "The agent will read them when you next write."
        )
    elif session.reports():
        text = (
            "Work the agent left running has ended, but what came back has "
            "already started as many turns as it may since your last "
            "message. The agent will read it when you next write."
        )
    else:
        return
    session.wake_cap_noted = True
    await session.emit({"type": "notice", "text": text})


def _take_waiting(
    session: Any, *, include_held: bool = True
) -> "tuple[str | None, list[str], list[Note]]":
    """What waits in ``session``'s inbox, taken for the turn starting
    now: what the person queued, as the turn's message (``None`` when
    they queued nothing) with the ids the shell shows waiting, and the
    rest as the reports the turn opens with.

    A drained note is delivered-but-unsettled, which the turn's pre hook
    would put back in the queue. These are not going to a tool result —
    they ARE the turn's message — so the delivery is closed here."""
    taken = session.inbox.drain_opening() if include_held else session.inbox.drain()
    if taken:
        session.inbox.settle()
    said = [note for note in taken if note.kind == "principal"]
    reports = [note for note in taken if note.kind != "principal"]
    message = "\n\n".join(note.text for note in said) if said else None
    return message, [note.id for note in said], reports


def _take_reports(session: Any) -> "list[Note]":
    """The reports waiting in ``session``'s inbox, taken for a turn the
    person starts: they go to the model ahead of the person's message,
    as a woken turn's do. A report waits when waking was off or spent,
    and a turn that called no tool would otherwise leave it waiting.
    What the person queued stays queued, for the turn's tool results
    or the chain after it."""
    # Some events (e.g. a library revision) are computed at opening and
    # have no pending row to inspect beforehand.
    taken = session.inbox.drain_opening()
    if not taken:
        return []
    said = [note for note in taken if note.kind == "principal"]
    if said:
        session.inbox.restore(said)
    session.inbox.settle()
    return [note for note in taken if note.kind != "principal"]


async def _one_turn(
    session: Any,
    message: str | None,
    registry: Any = None,
    from_queue: "list[str] | tuple[str, ...]" = (),
    reports: "list[Note] | tuple[Note, ...]" = (),
    *,
    scheduled_attempt: str | None = None,
) -> bool | None:
    """One agent turn; True when it finished normally.

    False means the run was cancelled or errored — the two endings
    after which nothing may start another turn on the human's behalf.

    ``message`` None is a turn ``reports`` started rather than the
    human: it opens with a `wake` event instead of a `user` one, so it
    is no edit anchor and no message of theirs, and the model is sent
    what came back and ``WAKE_MESSAGE`` (or ``REPORTS_WAKE_MESSAGE``,
    when no delegate's answer came). None comes back when there turned
    out to be nothing to deliver, and no turn ran.

    ``reports`` are notes the person did not send, taken from the inbox
    for this turn (``_take_waiting``): delegates' answers, which go to
    the model framed as mechanism (``delegates.answer_message``) and
    into the transcript as `delegate` events, and reports on calls,
    which follow them as `report` events. Both go ahead of the message,
    because they arrived first and the message is the instruction.

    ``from_queue`` names the queued messages this turn was started
    with, when it was: the shell has them on screen as waiting, and
    this is what tells it they are waiting no longer.
    """

    woken = message is None
    if woken:
        if not reports:
            # Withdrawn or taken since the wake was decided: no turn,
            # and nothing spent.
            return None
    answers = [note for note in reports if note.answer is not None]
    others = [note for note in reports if note.answer is None]
    state = _RunState()
    closing = False
    review = None
    skipped = False
    try:
        if (
            woken
            and session.name == curator.HOME
            and registry
            and registry.is_memory(session.name)
        ):
            # The turn lock serializes planning through receipt. Coalesced
            # notes are hints only, never authority to spend a model call.
            if registry.curator and any(
                n.origin == "review" and n.command == curator.COMMAND for n in reports
            ):
                planning = asyncio.create_task(
                    asyncio.to_thread(
                        curator.prepare,
                        session.ws,
                        registry.curator_directory,
                        registry.curator.max_sources,
                    )
                )
                # The worker may be writing the recovery record. Keep the
                # turn lock until it returns even during shutdown.
                try:
                    review = await asyncio.shield(planning)
                except asyncio.CancelledError:
                    review = await planning
                    raise
            if review is None:
                skipped = True
                return None
        if woken:
            if scheduled_attempt is not None and session.scheduled_budget is not None:
                # Reserve once for the entire turn, after planning has ruled
                # out a no-op. Provider resumes stay in the same turn.
                await asyncio.to_thread(registry.charge_scheduled_wake, session)
            else:
                session.wakes_left -= 1
        # head here = the workspace BEFORE this turn: the user event's
        # stamp is the undo anchor (check it out = unwind this turn)
        if woken:
            opening = {"type": "wake", "head": session.ws.head}
        else:
            opening = {"type": "user", "text": message, "head": session.ws.head}
        if from_queue:
            opening["from_queue"] = list(from_queue)
        await session.emit(opening)
        for note in answers:
            await session.emit(
                delegates.answer_event(_delegate_name(note), note.answer)
            )
        for note in others:
            await session.emit(report_event(note))
        if registry is not None:
            # A voice call that started or ended since the last turn, or
            # a message that came by voice, changes what the agent is told
            # and offered: the loop is rebuilt for it here, between runs.
            await asyncio.to_thread(registry.fit_to_call, session)
        see = getattr(session.driver, "prompt_images", False)
        if answers:
            wake_message = delegates.WAKE_MESSAGE
        elif any(note.origin for note in others) and all(
            (note.hold and note.origin) or note.passive for note in others
        ):
            wake_message = SCHEDULE_WAKE_MESSAGE
        else:
            wake_message = delegates.REPORTS_WAKE_MESSAGE
        prompt = "\n\n".join(
            [
                delegates.answer_message(_delegate_name(note), note.answer)
                for note in answers
            ]
            # Images a report carries go with the message where the
            # driver can send them; elsewhere the text names them as
            # left out rather than promising them.
            + ([render(others, vision=see, marked=False)] if others else [])
            + [wake_message if woken else message]
        )
        if review:
            prompt = review.prompt
        # Peer text belongs in the current user context. Resumes reuse it.
        if shared_skill_catalog() and session.shared_skills is not None:
            catalog = await asyncio.to_thread(session.shared_skills.catalog)
            if catalog:
                prompt = f"{catalog}\n\n{prompt}"
        await _follow_run(
            session, session.driver.run(prompt, others if see else []), state
        )
        failures = 0
        while state.errored is not None and not state.cancelled:
            failures += 1
            if failures > len(RESUME_BACKOFFS):
                break
            await _resume(session, state, failures)
        if state.cancelled:
            # a loop's history may leave a cancelled run out; keeping
            # it keeps the partial work in the agent's memory
            await asyncio.to_thread(
                _keep_aborted_run,
                session,
                state.run_id,
                state.stopped_why or STOPPED_BY_USER,
            )
            _settle_inbox(session)
        elif state.errored is not None:
            # Every resume failed too. The same skip-on-replay problem
            # for an errored run: without keeping it, "please continue"
            # replans from scratch while the workspace holds the work.
            said = _gave_up(failures, _short_middle(str(state.errored), 300))
            await session.emit({"type": "error", "message": _short_middle(said)})
            await asyncio.to_thread(_keep_aborted_run, session, state.run_id, said)
            _settle_inbox(session)
        elif review:
            reply = memory.committed_reply(session.ws, state.run_id)
            finished, review = review, None
            finished.finish(reply)
    except asyncio.CancelledError:
        cut, session.cut_reason = session.cut_reason, None
        if cut is not None:
            state.cancelled = True
            # Cut by a stop that could not wait for the run to start
            # (a delegate's, see StudioRunner): a stop, said as one.
            await session.emit({"type": "notice", "text": "turn stopped"})
            _keep_aborted_run(session, state.run_id, cut)
            _settle_inbox(session)
            raise
        closing = True
        # Cut from outside the loop, which is the studio shutting down
        # on a turn it cannot wait out. The `error` event is what the
        # human reads and what a delegate's runner reads its status
        # off, and keeping the run is what keeps the work the turn
        # really did in the agent's memory. Both run inline: the loop
        # this turn is on is closing under it, so there is no thread to
        # hand them to.
        await session.emit({"type": "error", "message": STOPPED_AT_SHUTDOWN})
        _keep_aborted_run(session, state.run_id, STOPPED_AT_SHUTDOWN)
        _settle_inbox(session)
        raise
    except Exception as e:
        # A failed run, or an exception out of the run loop — from the
        # first run or from its resume — ends the turn here. A loop's
        # history may skip an errored run (agno's does), so the run is
        # kept to hold the turn's real work in the agent's memory.
        await session.emit({"type": "error", "message": _short_middle(str(e))})
        await asyncio.to_thread(
            _keep_aborted_run, session, state.run_id, _short_middle(str(e), 300)
        )
        _settle_inbox(session)
        state.errored = state.errored or str(e)
    finally:
        if review:
            try:
                review.abort()
            except Exception:
                log.exception("Could not roll back memory review")
        if scheduled_attempt is not None:
            await _finish_scheduled_wake(session, scheduled_attempt, state, closing)
        # done BEFORE the lock releases: the buffer is the permanent
        # source of truth (replays reconstruct it forever), so a next
        # turn's `user` event must never precede this turn's `done`.
        # It carries the turn's run id and the workspace head at
        # turn end — the commit <-> conversation mapping that lets a
        # rewind put the agent's memory back in sync with the files.
        session.run_id = None
        session.running_call = None
        if not skipped:
            await session.emit(
                {"type": "done", "run_id": state.run_id, "head": session.ws.head}
            )
    return not state.cancelled and state.errored is None


async def _finish_scheduled_wake(
    session: Any, attempt: str, state: _RunState, closing: bool
) -> None:
    if not closing and (state.cancelled or state.errored is None):
        session.inbox.settle(attempt=attempt)
        session.schedule_failures = 0
        return

    session.inbox._requeue(attempt=attempt, tool_calls=state.tool_calls)
    session.schedule_failures += 1
    if (
        closing
        or not session.wake_ok
        or (session.shares_wake_allowance and session.wakes_left <= 0)
        or session.schedule_failures > len(SCHEDULE_RETRY_DELAYS)
    ):
        return
    delay = SCHEDULE_RETRY_DELAYS[session.schedule_failures - 1]
    session.schedule_retry_at = time.monotonic() + delay
    await session.emit(
        {
            "type": "notice",
            "text": f"Scheduled wake failed. Retrying in {delay:g}s.",
        }
    )


async def _resume(session: Any, state: _RunState, attempt: int = 1) -> None:
    """Resume a run that ended in a provider error, in place: one of the
    resumes ``RESUME_BACKOFFS`` allows, ``attempt`` counting from 1.

    A provider failure is an interruption, not a restart. By the time a
    run reports one, the model call has already retried it, so the run
    stopped mid-turn with its tool calls done and their files written.
    Restarting from the user message would forget that work while the
    files stay; resuming the SAME run keeps every message it has, and
    the model picks up after its last tool result. The driver continues
    the run in place under its own run id (agno would fork a completed
    run instead, which is why the run is kept only after this).

    A bounded number of times, with a growing wait (``RESUME_BACKOFFS``).
    When the last resume fails too, the turn ends: the run is kept as an
    interrupted turn, and the human decides what happens next. A stop
    pressed during a wait is honored — the turn ends stopped, not
    resumed.

    Only an interrupted run leads here. A failed one is not a provider
    hiccup the next call can clear — it is the studio, a tool hook or
    the loop itself failing — and resuming into it would repeat it.

    On return ``state`` says how the turn ended: ``cancelled`` for a
    stop, ``errored`` holding the resume's own error when it failed
    the same way, and neither when the resumed run completed. An
    resume that fails outright (the loop refusing it, say) raises to the
    turn's own handler.
    """
    wait = RESUME_BACKOFFS[attempt - 1]
    text = "provider error — resuming the turn where it stopped"
    if attempt > 1:
        text = (
            f"provider error again — resuming in {wait:g}s "
            f"(try {attempt} of {len(RESUME_BACKOFFS)})"
        )
    await session.emit({"type": "notice", "text": text})
    if await _stopped_while_waiting(session, state.run_id, wait):
        state.cancelled = True
        await session.emit({"type": "notice", "text": "turn stopped"})
        return
    # The part of the run that ran is kept by the resume, notes and
    # all: the model read whatever rode out on its tool results, so
    # their delivery is closed here rather than at the end of a run
    # that may not finish.
    _settle_inbox(session)
    state.errored = None
    assert state.run_id is not None  # an interrupted run has started
    await _follow_run(session, session.driver.resume(state.run_id), state)


async def _name_the_session(session: Any, registry: Any, source: TitleSource) -> None:
    """Generate the session's title when the cadence says one is due,
    and mark the moment in the transcript.

    The `title` event is not the write path — the manifest is — it is
    the temporal record, and it buys two things the manifest cannot. It
    marks WHEN the session got that name, so an edit's rewind can put
    the title back the way the conversation was; and it lets the shell
    relabel now instead of on the next rail poll. `title` is the label
    now in force, which under a human title is theirs — the row the
    human is looking at does not move — while `agent` is the generated
    name stored beneath it and `at_seq`/`turns` are the transcript
    cursor it was read from. A rewind puts those three back together:
    the name without its cursor would leave the cadence counting from
    a transcript that no longer exists.
    """
    try:
        await asyncio.to_thread(registry.retitle, session, source)
    except Exception as e:  # noqa: BLE001 - a name is never worth a turn
        log.info("titles: %s went unnamed (%s)", session.name, e)
