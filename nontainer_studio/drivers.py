"""The seam a session's turns drive a loop through.

A :class:`TurnDriver` runs the agent's loop and streams what happens as
nontainer's turn events (``nontainer.turns``): the run starting, deltas,
tool calls and their results, notes delivered on a result, folds, usage,
and how the run ended. ``turns.py`` reads that stream and nothing of the
loop behind it, so the studio's policy (the queue, waking, resuming a
provider error, the transcript's events) is one thing whatever loop a
session runs.

A session's loop is built from a :class:`DriverSpec`, whichever loop
it is: :class:`AgnoDriver` is agno's, :class:`AgexDriver` agex's.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from agno.run.cancel import ais_cancelled
from nontainer.adapters.agno import agno_images, cut_off, keep_aborted_run, tool_failed
from nontainer.adapters.wssessions import SessionDirectory
from nontainer.inbox import Inbox, Note, note_images, split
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

from .calls import Say
from .providers import RequestRefused

log = logging.getLogger(__name__)

__all__ = ["AgexDriver", "AgnoDriver", "DriverSpec", "TurnDriver"]


STOPPED_BY_USER = "stopped by the user"
"""Why a run the stop button ended stopped, as its closing note says on
either loop."""


@dataclass
class DriverSpec:
    """What a session's loop is built from, whichever loop it is."""

    session: str
    ws: Any
    runtime: Any
    """The session's app runtime, which ``test_app`` drives."""
    inbox: Inbox
    delegates: Any
    """The session's ``Sessions`` helper, whose answers the loop
    delivers on a tool result; ``None`` where it has none."""
    model: str
    """The model spec (``provider:model``)."""
    instructions: str
    vision: bool
    """Whether the model takes images: ``view_image``, and screenshots
    seen rather than named."""
    python_primer: str
    sessions_tool: Callable[..., str] | None
    """The studio's ``sessions`` tool, where the agent may delegate."""
    say: Say | None
    """The ``say`` tool's work, while a voice call is on this session."""
    compaction: Any
    """A ``nontainer.compaction.Policy``, or ``None`` for never."""
    tool_calls: int | None
    """The tool calls a turn may spend, or ``None`` for no cap."""
    detach: bool | float = False
    schedule_registry: Any = None
    """Whether a call may come back still running when the person
    speaks while it runs, its end arriving as a note later: nontainer's
    ``Toolset(detach=)``, ``True`` for its grace window or a number of
    seconds for another."""
    terminal_delegation: bool = False
    session_directory: SessionDirectory | None = None


def call_options(spec: DriverSpec) -> dict[str, Any]:
    """How a session's tools run their calls, the same on either loop.

    Each ``terminal``, ``run_python`` and ``test_app`` call runs on a
    fork of the session and lands its change when it ends, so the
    workspace is held only to start and to land one. With ``detach``, a
    call the person speaks over comes back still running and the agent
    answers them at once; the call's end arrives as a note in the
    inbox. ``wakes`` tells the agent to end its turn rather than wait
    on work that goes on after a call returns: the studio starts a turn
    when that work reports (``turns``)."""
    options = {}
    if spec.terminal_delegation:
        options.update(sessions=spec.delegates, sessions_interface="terminal")
    if spec.session_directory is not None:
        options["session_directory"] = spec.session_directory
    return {
        **options,
        "inbox": spec.inbox,
        "calls": "fork",
        "detach": spec.detach,
        "wakes": True,
        "schedule_registry": spec.schedule_registry,
    }


class TurnDriver(Protocol):
    """One session's loop, as the studio's turns drive it.

    ``run`` and ``resume`` stream one run's events: ``RunStarted`` first
    (its id is what ``cancel`` and ``resume`` take) and ``RunEnded``
    last. A run that raises ends ``failed`` rather than raising; only
    cancelling the task that reads the stream stops it otherwise.
    """

    prompt_images: bool
    """Whether :meth:`run` sends the images of the notes it is given
    with its prompt: the model sees images, and the loop can carry them
    on a prompt."""

    def run(self, prompt: str, notes: Sequence[Note] = ()) -> AsyncIterator[TurnEvent]:
        """A new run, opening with ``prompt``. ``notes`` are notes the
        prompt carries, rendered into it already: their images go with
        it when :attr:`prompt_images` says they can, in the order the
        prompt names them."""
        ...

    def resume(self, run_id: str) -> AsyncIterator[TurnEvent]:
        """Run ``run_id`` on from where it was interrupted, in place."""
        ...

    async def cancel(self, run_id: str | None, reason: str = STOPPED_BY_USER) -> None:
        """Stop ``run_id`` at its next chance, ``reason`` saying why in
        the run's closing note. Idempotent, and a run not running now
        records the intent (:meth:`is_cancelled`). ``None``, for a run
        not started yet, records the reason for whatever cuts it."""
        ...

    async def is_cancelled(self, run_id: str) -> bool:
        """Whether a stop has reached ``run_id``."""
        ...

    def keep(self, run_id: str | None, note: str) -> None:
        """Keep a run the studio ended early in the agent's memory,
        closed with ``note`` saying why."""
        ...


class AgnoDriver:
    """An agno ``Agent`` as a :class:`TurnDriver`.

    Each run is a nontainer turn on the workspace (``ws.turn``): the
    calls it starts are recorded under the turn's scope and run, which
    is what a stop or an edit cancels, and the turn's end lands the
    run's conversation in one commit. The turn ends before the run's
    ending is streamed, so the next turn can open as soon as it is read.

    Two things reach the stream from outside agno's own events: notes
    the inbox delivered on a tool result (``inbox.on_delivered``, on the
    tool's thread) and folds compaction made (:meth:`folded`, on the
    summary's thread). Each is handed to the loop the run is streamed
    on, so it lands in order: a delivery before the result it rode on,
    a fold before the model call it is for.
    """

    def __init__(
        self,
        agent: Any,
        inbox: Inbox,
        session: str,
        ws: Any = None,
        *,
        vision: bool = False,
    ) -> None:
        self.agent = agent
        self.inbox = inbox
        self.session = session
        self.prompt_images = vision
        # the workspace the agent's toolkit works in, whose log says how
        # each of its calls came out (see _AgnoEvents)
        self.ws = ws
        self._side: Callable[[TurnEvent], None] | None = None
        # why the last stop stopped the run, for its ending's note
        self._stop_reason = STOPPED_BY_USER
        inbox.on_delivered = self._delivered

    # -- the driver ---------------------------------------------------------

    def run(self, prompt: str, notes: Sequence[Note] = ()) -> AsyncIterator[TurnEvent]:
        media = {}
        if notes and self.prompt_images:
            images = agno_images(notes)
            if images:
                media["images"] = images
        return self._drive(
            lambda: self.agent.arun(prompt, stream=True, stream_events=True, **media)
        )

    def resume(self, run_id: str) -> AsyncIterator[TurnEvent]:
        # agno 3 continues an errored run in place, under its own id
        return self._drive(
            lambda: self.agent.acontinue_run(
                run_id=run_id,
                session_id=self.session,
                stream=True,
                stream_events=True,
            ),
            run_id=run_id,
        )

    async def cancel(self, run_id: str | None, reason: str = STOPPED_BY_USER) -> None:
        self._stop_reason = reason
        if run_id is not None:
            await self.agent.acancel_run(run_id)

    async def is_cancelled(self, run_id: str) -> bool:
        return await ais_cancelled(run_id)

    def keep(self, run_id: str | None, note: str) -> None:
        # agno's history leaves out runs whose status is error or
        # cancelled; this marks the run completed, closed with the note
        keep_aborted_run(getattr(self.agent, "db", None), self.session, run_id, note)

    # -- what reaches the stream from outside agno --------------------------

    def folded(self, fold: Any) -> None:
        """Compaction made ``fold`` in this session's run."""
        self._hand(Compacted.of(fold))

    def _delivered(self, notes: list[Note]) -> None:
        self._hand(Delivered(notes=tuple(DeliveredNote.of(n) for n in notes)))

    def _hand(self, event: TurnEvent) -> None:
        side = self._side
        if side is None:
            log.warning(
                "%s: %s arrived with no run streaming", self.session, event.kind
            )
            return
        side(event)

    def _open_turn(self, run_id: str | None) -> Any:
        """The nontainer turn a run drives, or ``None`` with no
        workspace to open one on."""
        if self.ws is None:
            return None
        return self.ws.turn(run_id, resume=run_id is not None, inbox=self.inbox)

    async def _drive(
        self, start: Callable[[], Any], *, run_id: str | None = None
    ) -> AsyncIterator[TurnEvent]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue()
        ended = object()
        self._side = lambda event: loop.call_soon_threadsafe(queue.put_nowait, event)
        events = _AgnoEvents(lambda: self._stop_reason, ws=self.ws)
        turn = self._open_turn(run_id)

        async def pump() -> None:
            try:
                try:
                    async for raw in start():
                        for event in events.feed(raw):
                            if turn is not None and isinstance(event, RunStarted):
                                turn.bind(event.run_id)
                            queue.put_nowait(event)
                    ending = events.end()
                except Exception as e:  # noqa: BLE001 - the run's ending, not ours
                    ending = events.end(failed=str(e))
                if turn is not None:
                    last = ending[-1]
                    assert isinstance(last, RunEnded)
                    _end_turn(turn, last.status, last.message)
                for event in ending:
                    queue.put_nowait(event)
            finally:
                if turn is not None and turn.open:
                    # the stream was abandoned (the studio stopped
                    # watching): the run is cut off where it stood
                    _end_turn(turn, "cancelled", self._stop_reason)
                # after whatever a thread handed over before the stream
                # ended, which is already queued behind it
                loop.call_soon_threadsafe(queue.put_nowait, ended)

        task = asyncio.create_task(pump())
        try:
            while (event := await queue.get()) is not ended:
                yield event
        finally:
            self._side = None
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


def _end_turn(turn: Any, status: Any, message: str | None) -> None:
    """End ``turn`` as its run ended. Best-effort: a turn left open
    would refuse every turn after it, so a failure to land the turn's
    commit is logged and the turn is released all the same."""
    try:
        turn.end(status, message=message)
    except Exception:  # noqa: BLE001 - the next turn must still open
        log.warning("could not end turn %s", turn.run_id, exc_info=True)


class _AgnoEvents:
    """agno's stream events as turn events, for one run.

    A ``RunError`` ends the run interrupted, so the studio resumes it in
    place, unless the provider refused the request (a
    :class:`~nontainer_studio.providers.RequestRefused`), which a resume
    would send again: that run fails. An exception out of the stream
    fails a run outright too.

    A stop that cuts a tool call off ends the run with no
    ``ToolCallCompleted`` for it, so a cancelled or failed run's
    ending answers each call still open, as the kept run does.
    """

    def __init__(
        self,
        stop_reason: Callable[[], str] = lambda: STOPPED_BY_USER,
        *,
        ws: Any = None,
    ) -> None:
        self.run_id: str | None = None
        self._stop_reason = stop_reason
        self._ws = ws
        # the calls started and not yet ended, by id, with their names
        self._open: dict[str, str] = {}
        self._cancelled = False
        self._error: str | None = None
        self._refused = False

    def feed(self, ev: Any) -> list[TurnEvent]:
        out: list[TurnEvent] = []
        run_id = getattr(ev, "run_id", None)
        if run_id and self.run_id is None:
            self.run_id = run_id
            out.append(RunStarted(run_id=run_id))
        kind = getattr(ev, "event", "")
        if kind == "RunContent":
            # native model thinking rides RunContent as a per-chunk
            # reasoning_content delta (Claude thinking, OpenRouter
            # reasoning, Gemini thoughts, Responses summaries); a chunk
            # can carry thinking, prose, or both
            thinking = getattr(ev, "reasoning_content", None)
            if isinstance(thinking, str) and thinking:
                out.append(ThinkingDelta(text=thinking))
            text = getattr(ev, "content", None)
            if isinstance(text, str) and text:
                out.append(TextDelta(text=text))
        elif kind == "ReasoningContentDelta":
            # the reasoning manager's stream (reasoning=True agents)
            thinking = getattr(ev, "reasoning_content", None)
            if isinstance(thinking, str) and thinking:
                out.append(ThinkingDelta(text=thinking))
        elif kind == "ToolCallStarted":
            tool = getattr(ev, "tool", None)
            args = getattr(tool, "tool_args", None)
            out.append(
                ToolStarted(
                    call_id=str(getattr(tool, "tool_call_id", None) or ""),
                    name=str(getattr(tool, "tool_name", None) or "?"),
                    args=args if isinstance(args, dict) else {},
                )
            )
            self._open[out[-1].call_id] = out[-1].name
        elif kind == "ToolCallCompleted":
            # A call that raised completes too, its error as the result,
            # and agno follows it with a ToolCallError: the flag on the
            # completed call says so. A call that came out failed without
            # raising (a non-zero exit, python that raised) is failed too:
            # the toolkit logged it, read here as the event arrives.
            tool = getattr(ev, "tool", None)
            result = getattr(tool, "result", "")
            self._open.pop(str(getattr(tool, "tool_call_id", None) or ""), None)
            out.append(
                ToolEnded(
                    call_id=str(getattr(tool, "tool_call_id", None) or ""),
                    name=str(getattr(tool, "tool_name", None) or "?"),
                    # the tool's own output: notes that rode out on it
                    # are the Delivered event before this one
                    result=split(result)[0]
                    if isinstance(result, str)
                    else repr(result),
                    is_error=tool_failed(self._ws, tool)
                    if self._ws is not None
                    else bool(getattr(tool, "tool_call_error", False)),
                )
            )
        elif kind == "ModelRequestCompleted":
            tokens = getattr(ev, "input_tokens", None)
            if tokens:
                out.append(
                    Usage(
                        input_tokens=int(tokens),
                        cached_tokens=int(getattr(ev, "cache_read_tokens", None) or 0),
                    )
                )
        elif kind == "RunCancelled":
            self._cancelled = True
        elif kind == "RunError":
            self._error = getattr(ev, "content", None) or "provider error"
            self._refused = getattr(ev, "error_type", None) == RequestRefused.type
        return out

    def end(self, failed: str | None = None) -> list[TurnEvent]:
        """How the run ended: a :class:`RunEnded`, after an ending for
        each call it cut off."""
        ended = self._ending(failed)
        if ended.status not in ("cancelled", "failed"):
            # an interrupted run resumes in place, and may yet end the call
            return [ended]
        note = ended.message or ended.status
        cut = [
            ToolEnded(call_id=call, name=name, result=cut_off(note), is_error=True)
            for call, name in self._open.items()
        ]
        self._open.clear()
        return [*cut, ended]

    def _ending(self, failed: str | None) -> RunEnded:
        if failed is not None:
            return RunEnded(status="failed", message=failed)
        if self._cancelled:
            return RunEnded(status="cancelled", message=self._stop_reason())
        if self._error is not None:
            status = "failed" if self._refused else "interrupted"
            return RunEnded(status=status, message=str(self._error))
        return RunEnded(status="completed")


def _agex_images(notes: Sequence[Note]) -> list[Any]:
    """The images the notes carry, as agex ``Image`` parts, in the order
    their rendered text names them."""
    from agex.record import Image

    return [
        Image(data=base64.b64encode(image.png).decode("ascii"), media_type="image/png")
        for image in note_images(notes)
    ]


class AgexDriver:
    """An agex session as a :class:`TurnDriver`.

    agex streams turn events itself, deliveries and folds among them,
    and keeps a cancelled or failed run with its closing note, so this
    passes its stream through. The session offers the studio's tools:
    a nontainer ``Toolset`` with the app runtime, the python primer and
    ``vision``, and the studio's own ``sessions`` tool in place of
    nontainer's, with ``say`` beside it while a call is on (agex's
    ``toolset=`` and ``tools=``).
    """

    def __init__(self, spec: DriverSpec, model: Any) -> None:
        try:
            from agex import Agent
        except ImportError as e:
            raise RuntimeError(
                "the agex loop needs agex: install nontainer-studio[agex]"
            ) from e
        from agex.providers import Settings
        from nontainer.adapters.render import PYTHON_UI_NOTE, resolve_tools_mode
        from nontainer.adapters.tools import Toolset

        from .providers import _effort, agex_extra

        ws = spec.ws
        primer = spec.python_primer
        if resolve_tools_mode(ws, "auto") == "split":
            # the studio renders artifacts beside the reply, so it is the
            # one to promise they do (as the agno toolkit's run_python)
            primer += PYTHON_UI_NOTE.replace(
                "__WS__", "" if ws.root == "/" else ws.root
            )
        toolset = Toolset(
            ws,
            apps=spec.runtime,
            python_primer=primer,
            vision=spec.vision,
            **call_options(spec),
        )
        tools = []
        if spec.sessions_tool is not None:
            tools.append(_sessions_tool(ws, spec.delegates, spec.sessions_tool))
        if spec.say is not None:
            tools.append(spec.say.for_agex())
        agent = Agent(
            model,
            primer=spec.instructions,
            settings=Settings(thinking=_effort(), extra=agex_extra(spec.model)),
            # counted per call, as agno's tool_call_limit is, however
            # many calls a reply makes
            max_tool_calls=spec.tool_calls,
            compaction=spec.compaction,
        )
        self.session = agent.session(
            ws,
            inbox=spec.inbox,
            sessions=spec.delegates,
            toolset=toolset,
            tools=tools,
        )
        self._cancelled: set[str] = set()
        self.prompt_images = spec.vision

    def run(self, prompt: str, notes: Sequence[Note] = ()) -> AsyncIterator[TurnEvent]:
        return self._follow(self.session.stream(prompt, images=_agex_images(notes)))

    def resume(self, run_id: str) -> AsyncIterator[TurnEvent]:
        # agex continues the last turn, which is the interrupted one
        return self._follow(self.session.stream(resume=True))

    async def cancel(self, run_id: str | None, reason: str = STOPPED_BY_USER) -> None:
        # recorded, so a stop pressed while no turn runs (between a
        # provider error and its resume) is still seen
        if run_id is not None:
            self._cancelled.add(run_id)
        # the run's closing note says who stopped it: told only that it
        # stopped, the next turn's model guesses why
        self.session.cancel(reason)

    async def is_cancelled(self, run_id: str) -> bool:
        return run_id in self._cancelled

    def keep(self, run_id: str | None, note: str) -> None:
        """agex keeps a cancelled or failed run with its closing note.
        An interrupted one the turn stops resuming (its resumes spent,
        or a stop pressed while it waited) would stay interrupted, with
        nothing saying it stopped, so it is closed here with ``note``:
        cancelled when the stop was pressed, failed otherwise."""
        runs = self.session.runs
        if not runs or runs[-1].run_id != run_id or runs[-1].status != "interrupted":
            return
        self.session.abandon(
            note, status="cancelled" if run_id in self._cancelled else "failed"
        )

    def folded(self, fold: Any) -> None:
        """agex streams its own folds; nothing reaches it from outside."""

    async def _follow(self, stream: Any) -> AsyncIterator[TurnEvent]:
        ended = False
        try:
            async for event in stream:
                yield event
            ended = True
        finally:
            if not ended:
                # an agex turn goes on when nobody watches it; the studio
                # stopping to watch (shutting down) means the turn stops
                self.session.cancel()


def _sessions_tool(ws: Any, delegates: Any, call: Callable[..., str]) -> Any:
    """The studio's ``sessions`` function as a tool in the protocol's
    shape, with the arguments nontainer's own ``sessions`` tool takes."""
    from nontainer.adapters.tools import Tool, ToolOutput, Toolset

    (nontainers,) = [
        t for t in Toolset(ws, sessions=delegates).tools() if t.name == "sessions"
    ]
    return Tool(
        name="sessions",
        description=call.__doc__ or nontainers.description,
        parameters=nontainers.parameters,
        call=lambda **arguments: ToolOutput(text=call(**arguments)),
    )
