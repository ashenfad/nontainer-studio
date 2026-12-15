"""Delegation in the studio: the ``SessionRunner`` that drives a
delegate's session to an answer, the messages that frame a delegate's
task and its answer, and ``DelegationMixin``, the registry's record of
who forked whom and what becomes of their branches.

nontainer owns the substrate of delegation — ``ws.fork`` makes the
child, ``nontainer.sessions.Sessions`` mints its name and keeps the job
table, ``ws-git merge`` brings its work back — and it deliberately owns
no loop. This is the loop: given a child session's name and a task, open
that session through the registry, run it exactly as a human turn runs,
and hand the prose back as the ``Answer``.

Three rules hold this together:

- **The child is assembled like any other session.** ``ws.fork`` makes a
  BRANCH; a branch is not a model, a toolkit, a python config or an app
  db. So the registry has to be able to build a session over a branch it
  did not create, and ``Registry.open`` already is that: it opens the
  branch, builds the same ``WorkspaceTools``, the same python config
  with the same app-db policy, and the same agent. The fork source
  supplies the live database. The asker owns the delegate's lifecycle.
- **The runner never takes the parent's turn lock.** Its run starts
  inside ``Sessions.ask`` while the parent's own turn is still running,
  so touching the parent's lock would deadlock the turn that asked. It
  takes the CHILD's lock, which nothing else holds.
- **The task arrives with a provenance header.** A delegate reads its
  task as the "user" message of its first turn, and the studio's user is
  a person. The header says whose delegation this is and what a fork
  means, so the mechanism is explicit rather than felt as an instruction
  from the human principal.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from nontainer import Answer, Ref, conversation
from nontainer.calltable import Child
from nontainer.errors import SessionsError
from nontainer.sessions import auntil_settled, jobs, render_answer

if TYPE_CHECKING:
    from .session import Session
    from .sessions import Registry

log = logging.getLogger(__name__)

DELEGATE_TURNS = 3
"""Turns a delegate may spend before its answer is CAPPED.

One agno run is one turn and already contains the whole tool loop, so
the first turn is the delegation and the rest are the runner asking a
delegate that stopped without a reply to finish. Three is room for two
such nudges — enough for a provider hiccup or a model that trails off
mid-tool-loop, and short enough that a delegate looping on a task it
cannot do resolves as ``capped`` instead of burning a session's budget.
"""

NUDGE = (
    "Your last turn ended without a reply. Say what you did and what you "
    "found, in prose — that text is the whole of what reaches the session "
    "that delegated this."
)

TRAILED_OFF = (
    "Your last turn ended on a lead-in with nothing after it: {tail!r}. "
    "Finish that step if it still matters, then reply with what you did "
    "and what you found — your reply is the whole of what reaches the "
    "session that delegated this, and right now it is that one line."
)


def _trails_off(text: str) -> bool:
    """Whether a reply stops on a lead-in: prose that announces what
    comes next ("Live smoke check (GETs only):") and then ends. The
    answer is the prose after the last tool call, so a model that
    stopped there answers with that line alone, and the report it meant
    to write after the step never reaches the asker."""
    return text.rstrip().endswith(":")


CAPPED = (
    "The delegate stopped without a reply and ran out of turns. Whatever "
    "it wrote is on its branch; read it before relying on it."
)


def provenance_header(
    parent: str, commit: str | None, source: str | None = None
) -> str:
    """How a delegated task introduces itself to the delegate.

    Mechanism, named as mechanism. The delegate's first turn looks
    exactly like a person typing, and a peer's request must not be able
    to pass for one — so the header says which session asked, from which
    commit, and what a fork does and does not reach.

    ``source`` is where the delegate was forked when that was not the
    session asking (``fork_from``), as the ask spelled it. The commit is
    then the source's, and a header that put it under the asker's name
    told the delegate its files were the asker's.
    """
    at = f" at commit {commit[:8]}" if commit else ""
    if source is not None:
        return (
            f"[delegated by session `{parent}` — this is the studio's "
            "delegation mechanism speaking, not the person at the keyboard]\n"
            f"Your workspace is a fork of `{source}`{at}, not of `{parent}`: "
            "its files and its cache, on a branch that is yours "
            f"alone. No file edits reach `{source}` or `{parent}` "
            "unless one merges your branch. Later file edits stay separate. "
            f"Your reply is the whole of what `{parent}` "
            "reads back, so answer with what you did and what you found.\n\n"
        )
    return (
        f"[delegated by session `{parent}`{at} — this is the studio's "
        "delegation mechanism speaking, not the person at the keyboard]\n"
        f"Your workspace is a fork of `{parent}`{at}: its files and its "
        "cache, on a branch that is yours alone. No file edits "
        f"reach `{parent}` unless it merges your branch. Later file edits "
        "stay separate. Your reply is the whole of what it "
        "reads back, so answer with what you did and what you found.\n\n"
    )


VERSIONING = (
    "Everything you write is your answer: the session that asked sees all "
    "of it, so you need not use ws-git to hand it over. A `ws-git commit` "
    "of your own is a checkpoint, and whatever you write after it is "
    "committed for you when you answer. It brings the "
    "work back itself, with `ws-git merge <your branch>` for all of it or "
    "`ws-git checkout <your branch> -- <paths>` for some.\n\n"
)


def shared_db(owner: str, *, environments: bool) -> str:
    """Identify the live database separately from the task's sender."""
    if environments:
        trial = (
            "test_app and ws-pytest share test data by default. For endpoint tests "
            "use `ws-curl --env test`. Plain ws-curl and ordinary Python use live data."
        )
    else:
        trial = (
            "For trial writes use `call(..., db=testdb)` in a test, "
            '`bind={"db": "testdb"}` in test_app and `ws-curl --bind db=testdb`. '
            "Unbound requests use live data."
        )
    return (
        f"Your `db` is `{owner}`'s live store. Writes take effect immediately. "
        "A failed read leaves the answer unknown. Report the error. "
        f"{trial} Inspect test rows with testdb.query(...).\n\n"
    )


def inherited_conversation(parent: str, owner: str | None = None) -> str:
    """The role a delegate forked with ``inherit="full"`` takes up.

    Such a delegate opens on a conversation — a person's requests and an
    agent's replies — and this message arrives as one more user turn.
    Left there, it reads as the person asking: it answers them, carries
    on the plan above, or delegates the way the conversation shows "it"
    doing. So the change of principal is said before the task, in the
    message rather than the system prompt, which stays the parent's and
    keeps its cached prefix.

    ``owner`` is the session whose conversation it is: the parent's own
    by default, and another session's when the delegate was forked from
    there (``fork_from``) — the session asking is not then the one whose
    turns the delegate is reading.
    """
    owner = owner or parent
    return (
        f"The conversation above is `{owner}`'s, as of the commit you were "
        f"forked at: its person's requests and its own replies. You are not "
        f"continuing it. You are a delegate of `{parent}` with one task, "
        f"below; this message is `{parent}` speaking, not its person, and "
        f"your answer goes back to `{parent}`. Do not address the person, do "
        "not carry on with the plan above beyond what the task asks, and do "
        "not hand the plan above to delegates of your own.\n\n"
    )


def brief(
    parent: str,
    commit: str | None,
    *,
    versioning: bool,
    inherited: bool = False,
    inherited_from: str | None = None,
    source: str | None = None,
    db_owner: str | None = None,
    environments: bool = False,
) -> str:
    """The whole frame a delegated task carries, ready to prepend.

    ``versioning`` is whether the delegate can type ``ws-git``, which
    is what its session recorded when it was wired: an agent whose
    terminal does not carry the verb would otherwise be taught a
    spelling it cannot run. ``inherited`` is whether the delegate
    opens on an inherited conversation (``inherit="full"``), which needs
    its change of role said first, and ``inherited_from`` the session
    that conversation is — the parent's unless it was forked elsewhere.
    ``source`` is that elsewhere, as :func:`provenance_header` takes it.
    """
    return (
        provenance_header(parent, commit, source)
        + (inherited_conversation(parent, inherited_from) if inherited else "")
        + (VERSIONING if versioning else "")
        + shared_db(db_owner or parent, environments=environments)
        + "The task follows.\n\n"
    )


WAKE_MESSAGE = (
    "[the studio's delegation mechanism speaking, not the person at the "
    "keyboard: they have said nothing new. This turn started because the "
    "delegate answers above arrived after your last turn ended. Act on "
    "them as your plan calls for: review and merge what is ready, ask "
    "again for what failed. If other delegates are still working, end "
    "the turn saying what you are waiting for: each answer wakes you "
    "again. If there is nothing to do, end the turn.]"
)
"""What a turn that delegates' answers started is sent in the slot a
person's message occupies, after the answers themselves."""

REPORTS_WAKE_MESSAGE = (
    "[the studio speaking, not the person at the keyboard: they have said "
    "nothing new. This turn started because the reports above, on work you "
    "left running, arrived after your last turn ended. Act on them as your "
    "plan calls for: tell the person what came of the work they were "
    "waiting on, and carry on with what it unblocks. If other calls or "
    "delegates are still working, end the turn saying what you are waiting "
    "for: each one wakes you again when it ends. If there is nothing to do, "
    "end the turn.]"
)
"""What a turn that reports on the agent's own calls started is sent, in
place of :data:`WAKE_MESSAGE`, when no delegate answer came with them."""


def answer_run(answer: Answer) -> dict:
    """The run an answer came from, for its `delegate` event: when it
    started and finished, from the provenance nontainer stamps on it.

    A delegate given a second task answers again under the same name,
    so a card shows how long the run behind this answer took rather
    than how long the delegate's latest one did."""
    run = {}
    for key in ("started", "finished"):
        value = (answer.provenance or {}).get(key)
        if isinstance(value, (int, float)):
            run[key] = value
    return run


def answer_event(name: str, answer: Answer) -> dict:
    """The `delegate` event for ``name``'s ``answer``: the record that
    it reached the session, however it did (collected for a turn, on a
    tool result, or as the `sessions` tool's own result)."""
    return {
        "type": "delegate",
        "name": name,
        "status": answer.status,
        "text": answer_message(name, answer),
        **answer_run(answer),
    }


class ReadsAnswers:
    """A session's ``Sessions`` helper, noting each answer it hands
    back. ``ask`` with ``wait`` and ``result`` return one, collected
    (its pending note taken back), and the `sessions` tool returns it
    to the model as the call's result: the transcript shows it as a
    `delegate` event once the run reports that call ended."""

    def __init__(self, helper: Any) -> None:
        self._helper = helper
        self.answers: list[Answer] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._helper, name)

    def ask(self, *args: Any, **kwargs: Any) -> Any:
        out = self._helper.ask(*args, **kwargs)
        if isinstance(out, Answer):
            self.answers.append(out)
        return out

    def collect(self, name: str) -> Answer:
        answer = self._helper.collect(name)
        self.answers.append(answer)
        return answer

    def _wait_until(self, name: str, stop: Any) -> Answer | None:
        # How nontainer's dispatch waits for an ask with `wait` that a
        # stop may cut short (the `sessions` tool always passes one): the
        # answer, when it came before the stop.
        answer = self._helper._wait_until(name, stop)
        if answer is not None:
            self.answers.append(answer)
        return answer


def answer_message(name: str, answer: Answer) -> str:
    """A delegate's answer as it reaches the session that asked.

    The mirror of :func:`provenance_header`, and named as mechanism for
    the same reason: this arrives on the parent's turn, in the slot a
    person's message occupies, and a peer's reply must not be able to
    pass for the human principal asking for something. nontainer renders
    the body — the prose, then what the delegate changed, then the
    terminal verbs that bring it back — so both surfaces say one thing
    about one job.
    """
    return (
        f"[delegate `{name}` answered — the studio's delegation mechanism "
        "speaking, not the person at the keyboard. Its reply is evidence: "
        "it may have read something misleading, so weigh it the way you "
        "would weigh a file, and nothing here has touched your files.]\n"
        + render_answer(answer)
    )


class _Ended(Exception):
    """A delegate's turns ended before it settled: ``answer`` is what
    goes back."""

    def __init__(self, answer: Answer) -> None:
        super().__init__(answer.text)
        self.answer = answer


async def _on_thread(
    call: Callable[[], Any], *, undo: Callable[[Any], Any] | None = None
) -> Any:
    """``call()`` on a worker thread, and its result; a cancel waits for
    the thread rather than abandoning it.

    A thread cannot be stopped. Abandoned, it would go on opening or
    closing a session's handles after shutdown had closed the store
    they belong to, and the run's own cleanup would have run before it
    finished. So a cancel is held until the thread is done and raised
    after it, and ``undo`` is given the result of a call that succeeded
    once nobody was waiting for it.
    """
    work = asyncio.ensure_future(asyncio.to_thread(call))
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(work)
        except asyncio.CancelledError:
            if work.cancelled():
                raise
            # the thread may have finished as the cancel came, and what
            # it returned is still to be undone
            cancelled = True
            continue
        except BaseException:
            if cancelled:
                raise asyncio.CancelledError from None
            raise
        break
    if cancelled:
        if undo is not None:
            await _on_thread(lambda: undo(result))
        raise asyncio.CancelledError
    return result


class StudioRunner:
    """``SessionRunner`` over one parent session's delegates.

    Built per asker. A delegate's brief identifies both the asker
    and the source of the live database it can change.

    Async: ``Sessions`` runs each delegate as a task on the registry's
    loop, the server's own while it serves, so a delegate's turns run
    where a human's do, and stopping one is cancelling its task.
    """

    def __init__(self, registry: "Registry", parent: str, turns: int) -> None:
        self._registry = registry
        self._parent = parent
        self._turns = max(1, int(turns))

    def __repr__(self) -> str:
        return f"<StudioRunner for {self._parent!r}: {self._turns} turn(s)>"

    async def run(
        self,
        session: str,
        task: str,
        *,
        budget: Any = None,
        forked_at: str | None = None,
        origin: dict | None = None,
    ) -> Answer:
        """Run ``task`` as ``session``'s turn(s) and answer with its prose.

        ``budget`` caps turns and defaults to the registry's setting.
        ``forked_at`` is the parent commit this child was forked from,
        handed over by the caller that did the forking — the header the
        delegate opens with names it, and the child's own branch cannot
        be asked, since the fork writes commits of its own on top.

        A run that starts once the studio is shutting down answers
        ``failed`` at once rather than start a turn nothing would wait
        for. One stopped mid-turn is cancelled, which ends its job
        cancelled; its transcript says why (``_run_turn``).

        The child's handles are released at the end either way: its
        branch is what the parent merges from, and an agent, a workspace
        and a sqlite connection held open per finished delegate would
        outlive every reason to have them.
        """
        registry = self._registry
        if registry.stopping:
            return _shut_down()
        turns = self._budget(budget)
        parent = self._parent
        child = await _on_thread(
            lambda: registry.open_delegate(parent, session, recorded=True),
            # a child opened as the run was cancelled is let go here,
            # since the release below is never reached
            undo=lambda _: registry.release(session),
        )
        try:
            # Shutdown can begin while the child opens, and nothing
            # would wait for its turn.
            if registry.stopping:
                return _shut_down()
            brief = await _on_thread(lambda: self._brief(child, forked_at))
            if origin and origin.get("fire"):
                brief += (
                    f"[Workspace schedule `{origin['schedule']}` requested this task. "
                    "Work from the scheduled snapshot and return a report to the "
                    "schedule. You cannot delegate further.]\n\n"
                )
            return await self._answer(child, brief + task, turns)
        finally:
            await _on_thread(lambda: registry.release(session))

    async def _answer(self, child: "Session", prompt: str, turns: int) -> Answer:
        """The delegate's turns, run until it settles (``auntil_settled``),
        and what it answers with.

        A turn's reply is its prose. One that has none is nudged
        (``NUDGE``), and the task and its nudges spend ``turns``; past
        them the answer is ``capped``. A turn that errored ends with a
        ``failed`` answer. A reply while delegates of its own are out is
        the delegate waiting for them, as the primer tells every agent
        to: their answers wake it, as they wake a human's session,
        spending its wake budget rather than ``turns``, and its answer is
        the reply it gives once they are in. A settled reply that trails
        off on a lead-in is asked to finish, on ``turns`` as a nudge is.
        """
        asked = 0  # turns the budget counts: the task and the nudges
        partial = ""  # a reply that trailed off, kept if nothing better comes

        async def run_turn(message: str | None) -> str:
            nonlocal asked
            while True:
                if message is not None:
                    if asked == turns:
                        raise _Ended(_capped(partial))
                    asked += 1
                text, error = await self._turn(child, message)
                # The error first, and always. A turn that streamed prose
                # and THEN died has both, and prose that simply stops
                # reads as a finished answer — so a run that failed says
                # so, whatever it managed to say on the way.
                if error:
                    raise _Ended(
                        Answer(text=_failed_text(text, error), status="failed")
                    )
                if text:
                    return text
                message = NUDGE

        try:
            while True:
                settled = await auntil_settled(
                    run_turn,
                    child.delegates,
                    child.inbox,
                    prompt=prompt,
                    max_wakes=max(0, child.wakes_left),
                )
                if settled.unread:
                    return Answer(
                        text=_unwaited_text(settled.reply, list(settled.unread))
                    )
                # A lead-in is unfinished only when nothing is coming:
                # "Waiting for results:" with delegates of its own still
                # out is a wait, not a stop.
                if not _trails_off(settled.reply):
                    return Answer(text=settled.reply)
                partial = settled.reply
                tail = partial.rstrip().splitlines()[-1][-120:]
                prompt = TRAILED_OFF.format(tail=tail)
        except _Ended as ended:
            return ended.answer

    # -- internals ---------------------------------------------------------

    def _budget(self, budget: Any) -> int:
        """``budget`` as a turn count, or the registry's default.

        Anything that is not a positive whole number falls back rather
        than raising: the budget comes from a model's tool call, and a
        delegate that never starts because the argument was ``"two"`` is
        a worse failure than one that runs on the default.
        """
        try:
            turns = int(budget)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return self._turns
        return turns if turns > 0 else self._turns

    def _brief(self, child: "Session", forked_at: str | None) -> str:
        """The header the delegate's first turn opens with.

        Whether it carries the ws-git half is the child session's own
        record of whether the verb was installed — the same answer the
        child's primer was built from, so one session is never told two
        things about one verb.
        """
        owner = self._inherited(child, forked_at)
        return brief(
            self._parent,
            forked_at,
            versioning=child.wsgit,
            environments="ws-env" in child.ws.runtime.commands,
            inherited=owner is not None,
            inherited_from=owner,
            source=self._fork_source(child.name),
            db_owner=self._registry._manifest()["sessions"][child.name].get(
                "db_source"
            ),
        )

    def _fork_source(self, name: str) -> str | None:
        """Where ``name`` was forked when it was not the parent: the
        session of a ``session@commit``, or the word the ask gave (a
        session or a store tag). ``None`` for a fork of the parent.

        nontainer records the child, origin and all, before it hands the
        run over, so the parent's call table already holds it here.
        """
        child = self._registry.child_record(self._parent, name)
        origin = child.origin if child is not None else None
        if not origin:
            return None
        return origin[0].partition("@")[0] or origin[0]

    @staticmethod
    def _inherited(child: "Session", forked_at: str | None) -> str | None:
        """The session whose conversation the delegate opens on, or None.

        A session for the first turn of a fork made with
        ``inherit="full"``: the runs it holds are exactly the ones held
        at the fork point, none of them its own. A ``fresh`` fork holds
        none, and a resumed delegate holds runs of its own past the fork,
        and neither needs to be told whose conversation it is reading.

        The session named is the one the fork rebound the conversation
        from (the conversation index's ``forked_from``), which is the
        fork point's own session: the parent, or wherever ``fork_from``
        started the delegate.
        """
        if forked_at is None:
            return None
        provider = child.ws.provider
        mine = conversation.index_of(child.ws)
        try:
            at = conversation.index_at(provider, forked_at)
        except Exception:  # noqa: BLE001 - an unreadable point inherits nothing
            return None
        if mine is None or not mine.runs or at is None or mine.runs != at.runs:
            return None
        return mine.forked_from or at.session or ""

    async def _turn(
        self, child: "Session", prompt: str | None
    ) -> tuple[str, str | None]:
        """One turn, run the way a human's turn runs; its prose and error.

        ``_run_turn`` is the studio's agent loop — the same streaming,
        the same transcript events, the same repair of an aborted run —
        so a delegate's session records what it did in the same shape
        every other session does. ``prompt`` None is a woken turn, which
        opens with the answers and notes waiting for it. Imported here
        rather than at load time because ``turns`` imports this module
        for the messages that frame an answer, and two modules importing
        each other at load would close a cycle.

        The registry goes with it, as it does from the routes: a turn
        run with one is a turn that can wake, title and listen like any
        other.

        The only TURN lock this touches is the child's: the parent's
        turn is still running, and reaching for its lock would deadlock
        it. It is taken without blocking the loop, which every other
        turn shares.
        """
        from .turns import _run_turn

        while not child.turn_lock.acquire(blocking=False):  # _run_turn releases it
            await asyncio.sleep(_LOCK_POLL)
        since = child.next_seq
        # A task of its own, held where a human's turn is, so a cancel of
        # this run stops the turn the way the stop button does: its run
        # ended with a note, its running call interrupted, its own
        # delegates stopped. Only the studio shutting down cuts it.
        turn = asyncio.ensure_future(_run_turn(child, prompt, self._registry))
        child.turn_task = turn
        cancelled = False
        stopping: asyncio.Future | None = None
        while True:
            try:
                await asyncio.shield(turn)
                break
            except asyncio.CancelledError:
                if turn.done():
                    raise  # the turn itself was cut, and has said so
                cancelled = True
                if self._registry.stopping:
                    turn.cancel()
                elif stopping is None:
                    stopping = asyncio.ensure_future(_stop_turn(child, turn))
        if cancelled:
            raise asyncio.CancelledError
        return _reply(child, since)


#: How often a delegate's turn looks again for its session's turn lock
#: while something else holds it, in seconds.
_LOCK_POLL = 0.05

#: How long a stopped delegate's turn may take to name its run before
#: it is cut instead, in seconds.
_RUN_ID_WAIT = 2.0


async def _stop_turn(child: "Session", turn: asyncio.Future) -> None:
    """Stop ``child``'s turn as the stop button would, once its run has
    an id to cancel by; one that never gets one is cut, as a stop."""
    from .drivers import STOPPED_BY_USER
    from .turns import stop

    deadline = asyncio.get_running_loop().time() + _RUN_ID_WAIT
    while child.run_id is None and not turn.done():
        if asyncio.get_running_loop().time() >= deadline:
            # the reason first, where the run's note will read it
            child.cut_reason = STOPPED_BY_USER
            await child.driver.cancel(None, STOPPED_BY_USER)
            turn.cancel()
            return
        await asyncio.sleep(_LOCK_POLL)
    if not turn.done():
        await stop(child)


SHUT_DOWN = "the studio shut down"
"""Why a delegate asked for as the studio stopped did nothing."""


def _shut_down() -> Answer:
    """The answer of a delegate whose run met the studio shutting down."""
    return Answer(text=_failed_text("", SHUT_DOWN), status="failed")


def _capped(partial: str) -> Answer:
    """The answer of a delegate that ran out of turns without a reply,
    with the reply that trailed off when it gave one."""
    if partial:
        return Answer(text=partial + "\n\n" + CAPPED, status="capped")
    return Answer(text=CAPPED, status="capped")


def _clip(text: Any, limit: int) -> str | None:
    """``text`` cut to ``limit`` characters, marked where it was cut."""
    if text is None:
        return None
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _trim_args(args: Any) -> Any:
    """A tool call's arguments small enough to send every few seconds:
    long strings clipped, a long list replaced by one of the same
    length (a step line counts actions, it does not read them), and a
    large object dropped."""
    if not isinstance(args, dict):
        return _clip(args, 200) if isinstance(args, str) else None
    out: dict[str, Any] = {}
    for key, value in args.items():
        if isinstance(value, str):
            out[key] = _clip(value, 200)
        elif isinstance(value, list):
            out[key] = (
                value
                if len(json.dumps(value, default=str)) <= 400
                else [None] * len(value)
            )
        elif isinstance(value, dict):
            if len(json.dumps(value, default=str)) <= 400:
                out[key] = value
        else:
            out[key] = value
    return out


def _unwaited_text(text: str, names: list[str]) -> str:
    """A delegate's reply when its own delegates were still out and it
    could not be woken again to read them."""
    return (
        f"{text}\n\n[the studio: this delegate's own delegates "
        f"{', '.join(f'`{n}`' for n in names)} had not been read when it "
        "ran out of wakes, so this reply was written without their answers]"
    )


def _failed_text(text: str, error: str) -> str:
    """A failed run's answer: what the delegate said, and why it stopped.

    Both halves, because either alone misleads the caller. A bare error
    throws away work the delegate did and described, and partial prose
    on its own is indistinguishable from a delegate that finished.
    """
    if not text:
        return error
    return f"{text}\n\n[the delegate's run failed: {error}]"


#: Transcript events that end a run of the delegate's prose: what it
#: wrote before one of these was narration on the way, not its answer.
_BREAKS_PROSE = frozenset(
    {"tool_start", "tool_end", "interject", "report", "delegate", "compaction"}
)


def _reply(child: "Session", since: int) -> tuple[str, str | None]:
    """The answer and the error of the turn that began at seq ``since``.

    Read off the transcript rather than returned by the loop: the
    transcript is what the turn actually produced, streamed deltas and
    all, and it is the same text a human would have read.

    The answer is the delegate's last run of prose: what it wrote after
    its last tool call. A model may narrate between calls ("Path is
    wrong; try relative."), and joining every word of the turn glued
    those notes, with no space between them, onto the front of the
    answer. A turn that ended on a tool call answers with the last prose
    it did write.
    """
    runs: list[list[str]] = [[]]
    error: str | None = None
    for event in child.snapshot():
        if event.get("seq", -1) < since:
            continue
        kind = event.get("type")
        if kind == "text":
            runs[-1].append(event.get("delta", ""))
        elif kind in _BREAKS_PROSE:
            if runs[-1]:
                runs.append([])
        elif kind == "error":
            error = event.get("message")
    for run in reversed(runs):
        text = "".join(run).strip()
        if text:
            return text, error
    return "", error


class DelegationMixin:
    """Delegates as the registry keeps them, as part of ``Registry``:
    who forked whom and how deep, what each parent's call table says of
    its delegates, retention and the sweep, the runs a shutdown stops,
    and whether what came back may wake a session.

    nontainer's call table is the record of each delegate: one row per
    run, and a record of the child (its pin, its fork point, whether an
    edit unsaid it). The studio's manifest keeps only ``{child:
    parent}``, the index the rail, the depth cap and the delete cascade
    read without opening a table.

    A mixin over the registry's state (``_lock``, ``_store``,
    ``_sessions``, ``_stopping``) and its manifest methods, which
    ``Registry`` brings.
    """

    @property
    def delegate_ttl(self) -> float:
        """The retention TTL in SECONDS, which is what sweeps take.
        The setting is hours because that is the unit the decision is
        made in; 0 means no sweep."""
        return self.delegate_ttl_hours * 3600

    def answers_returned(self, owner: str, result: str, answers: list[Answer]) -> None:
        """``answers``, which ``owner``'s `sessions` tool is returning
        to the model as ``result``: held on the session until the run
        reports the call ended, and then shown in the transcript as
        `delegate` events (see ``turns._follow_run``)."""
        session = self.get(owner)
        if session is None:
            return
        session.hold_returned(result, [a for a in answers if a.branch])

    def may_wake(self, session: Session) -> bool:
        """Whether what came back while ``session`` was idle should start
        a turn on it: a delegate's answer, or a report on a call it left
        running (``Session.reports``).

        Yes when one of those waits in its inbox, the session's last
        turn was not stopped or errored, and the applicable allowance
        has credit. Enrolled schedules have their own rolling limit. A
        delegate is excluded: its runner already drives its turns to a
        reply, and a turn woken under it would run outside that budget.
        Cheap checks first: this is asked of every live session about
        once a second.
        """
        if self.is_memory(session.name) and not self.curator:
            return False
        if not session.wake_ok:
            return False
        budget = session.scheduled_budget
        if session.shares_wake_allowance and session.wakes_left <= 0:
            return False
        reports = session.reports()
        if not reports or self.is_delegate(session.name):
            return False
        if budget is None:
            return True
        if any(n.hold and n.origin for n in reports) and budget.retry_at() is None:
            return True
        return session.wakes_left > 0 and any(
            not (n.hold and n.origin) for n in reports
        )

    def is_delegate(self, name: str, manifest: dict | None = None) -> bool:
        """Whether ``name`` is a session somebody forked as a delegate.

        Recorded, never inferred. nontainer scopes a child under the
        session that asked for it (``analyst.sleepy-otter``, dot-
        separated because a session id is a branch name and holds no
        path separator), but that is NAMING: ``analyst.notes`` typed by
        a human is an ordinary session, and reading ownership off the
        prefix would hide it from the rail and delete it with
        ``analyst``. What makes a session a delegate is the record the
        studio wrote when it opened one (see :meth:`open_delegate`).

        Pass ``manifest`` to answer for a batch without re-reading it.
        """
        return self.parent_of(name, manifest) is not None

    def parent_of(self, name: str, manifest: dict | None = None) -> str | None:
        """The session that forked ``name``, or ``None`` for one nobody
        forked — the delegates record asked about a single name.

        Pass ``manifest`` to answer for a batch without re-reading it.
        """
        entry = (manifest or self._manifest())["delegates"].get(name)
        return entry["parent"] if entry is not None else None

    def delegates_of(self, name: str, manifest: dict | None = None) -> list[str]:
        """Every session forked under ``name``, delegates of delegates
        included — the subtree that goes when ``name`` goes."""
        record = (manifest or self._manifest())["delegates"]
        found: list[str] = []
        frontier = [name]
        while frontier:
            parent = frontier.pop()
            children = sorted(
                child
                for child, entry in record.items()
                if entry["parent"] == parent and child not in found
            )
            found.extend(children)
            frontier.extend(children)
        return found

    def depth_of(self, name: str, manifest: dict | None = None) -> int:
        """How many delegations deep ``name`` sits: ``0`` for a session
        a human started, ``1`` for a delegate of one, ``2`` for a
        delegate of that.

        Walked over the delegates record, which is the only thing that
        says who forked whom — a dotted name is a naming convention,
        and `analyst.notes` a human typed is nobody's delegate. A
        parent already on the walk ends it, so a record that somehow
        names a cycle answers rather than spinning.

        Pass ``manifest`` to answer for a batch without re-reading it.
        """
        record = (manifest or self._manifest())["delegates"]
        depth = 0
        seen = {name}
        entry = record.get(name)
        while entry is not None and entry["parent"] not in seen:
            depth += 1
            seen.add(entry["parent"])
            entry = record.get(entry["parent"])
        return depth

    def at_depth_cap(self, name: str, manifest: dict | None = None) -> bool:
        """Whether ``name`` has reached the nesting cap and may not
        delegate.

        Asked of the record rather than of the session, so it answers
        for a delegate whose branch this process has never opened, and
        asked afresh on each ask rather than frozen when the agent was
        built: the record is what a restart keeps.
        """
        cap = self.delegate_depth
        return cap > 0 and self.depth_of(name, manifest) >= cap

    def _delegate_db(
        self, parent: str, child: Child | None, manifest: dict
    ) -> tuple[str, str]:
        """Resolve the recorded fork point once, before the child starts.

        Nontainer records session sources as session@commit and store tags
        as a bare commit. Never reinterpret a vanished tag as a session.
        """
        # A schedule forces fork_from to its scratch snapshot. That branch
        # belongs to the home workspace and has no independent database.
        if child is None or child.origin is None or child.fire is not None:
            if db := self._db_of(parent, manifest):
                return parent, db
            raise SessionsError(f"No live database for parent {parent!r}")
        given, commit = child.origin
        source = child.source or ""
        if "@" in source:
            ref = Ref.parse(source)
            if ref.tag is None and (db := self._db_of(ref.session, manifest)):
                # A deleted session's name can have been reused since the fork.
                with self._store.resolve(ref):
                    return ref.session, db
            tag = ref.tag
        else:
            tag = given
        if tag:
            for app in manifest["apps"].values():
                if app.get("db") and any(
                    row.get("origin") == tag and row.get("commit") == commit
                    for row in app["versions"].values()
                ):
                    return tag, app["db"]
        raise SessionsError(
            f"No live database for {given!r}. Fork from a Studio session "
            "or a published app's origin tag, or use ws-git to read files."
        )

    def open_delegate(
        self, parent: str, name: str, *, recorded: bool = False
    ) -> Session:
        """The asker owns retention and cancellation. The fork source
        supplies the live database. Keep the original binding on resume,
        including delegates created before source binding was supported.
        """
        with self._lock:
            manifest = self._manifest()
            if name in manifest["delegates"]:
                if self.parent_of(name, manifest) != parent:
                    raise SessionsError(f"{name!r} belongs to another parent")
                return self.open(name)
            if name in manifest["sessions"]:
                raise SessionsError(f"{name!r} is already a Studio session")
            child = None
            if recorded:
                table = self._table_of(parent)
                child = table.children().get(name) if table is not None else None
                if child is None:
                    raise SessionsError(f"Missing fork record for {name!r}")
            owner, db = self._delegate_db(parent, child, manifest)
            manifest["delegates"][name] = {"parent": parent}
            manifest["sessions"][name] = {"db": db, "db_source": owner}
            self._save_manifest(manifest)
        try:
            # The branch already exists, and this call reserved its row.
            return self.open(name, minting=True)
        except BaseException:
            # An unopened name whose record stayed would hide a session
            # that does not exist from a rail that never showed it, and
            # would put it on the parent's deletion list.
            with self._lock:
                self._unrecord(name)
            raise

    # -- what a parent's call table says of its delegates -------------------

    def _table_of(self, name: str) -> Any:
        """``name``'s call table: the live session's own, which knows
        the runs in flight in this process, or the store's for a session
        that is not open. ``None`` for a branch that is gone, whose
        table went with it."""
        session = self._sessions.get(name)
        if session is not None and session.call_table is not None:
            return session.call_table
        if not self._store.exists(name):
            return None
        return self._store.calls(name)

    def _delegates_in(
        self, parent: str
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """``parent``'s children as its call table records them, by
        name, each one's latest run's row, and each one's job (unsaid
        ones included). All empty for a table that can't be read: the
        manifest still says who forked whom."""
        try:
            table = self._table_of(parent)
            if table is None:
                return {}, {}, {}
            children = table.children()
            latest: dict[str, Any] = {}
            for call in table.calls():  # oldest first
                if call.child is not None:
                    latest[call.child] = call
            found = {job.name: job for job in jobs(table, unsaid=True)}
        except Exception as e:  # noqa: BLE001 - the manifest answers instead
            log.info("delegates: %s's call table could not be read (%s)", parent, e)
            return {}, {}, {}
        return children, latest, found

    def child_record(self, parent: str, name: str) -> Any:
        """``parent``'s call table's record of child ``name``, or
        ``None``."""
        return self._delegates_in(parent)[0].get(name)

    def _pinned(self, name: str, manifest: dict, tables: dict) -> bool:
        """Whether ``name``'s parent pinned it, reading each parent's
        table once per ``tables`` (a cache the caller holds)."""
        entry = manifest["delegates"].get(name)
        if entry is None:
            return False
        parent = entry["parent"]
        if parent not in tables:
            tables[parent] = self._delegates_in(parent)[0]
        child = tables[parent].get(name)
        return bool(child is not None and child.pinned)

    def _held(self, name: str, manifest: dict, tables: dict) -> list[str]:
        """Branches under ``name`` that must stand: pinned, or held open
        by this registry. Caller holds ``_lock``.

        The subtree goes with its root, so this is what decides whether
        the root goes at all. An OPEN branch is in here for the same
        reason a pinned one is, plus a harder one: a handle pins its
        branch, and asking the store to delete it raises in the middle
        of a sweep that had other branches to take.
        """
        return sorted(
            child
            for child in self.delegates_of(name, manifest)
            if child in self._sessions or self._pinned(child, manifest, tables)
        )

    def sweep(self) -> list[str]:
        """Delete what sessions' finished work left behind once it has
        gone unused for the TTL, and return what went, sorted.

        Each session's call table sweeps its own
        (:meth:`CallTable.sweep <nontainer.calltable.CallTable.sweep>`):
        the scratch session of a call that ended held or lost, and the
        branch of a delegate that is not pinned, has no run in flight
        and has been idle for the TTL. The studio adds what it spares:
        a delegate this registry holds open, since deleting the branch
        under a live workspace would leave it reading a head nothing
        reaches, and one whose own delegates hold a branch that must
        stand (pinned or open). A swept delegate's own delegates go with
        it, as its record goes from the manifest, its session rows and
        its transcript.

        ``0`` hours disables it. Runs when the registry opens and on
        the server's timer, and nowhere else.
        """
        ttl = self.delegate_ttl
        if ttl <= 0:
            return []
        # One critical section for the whole sweep: what is held is read
        # off the record and the open sessions, and a sweep that let
        # either move between deciding and deleting would spare the
        # wrong subtree. The lock is reentrant, so the store deletions
        # underneath may reach back through `workspace_for`.
        with self._lock:
            manifest = self._manifest()
            record = manifest["delegates"]
            tables: dict[str, dict] = {}
            spare = sorted(
                child
                for child in record
                if child in self._sessions or self._held(child, manifest, tables)
            )
            swept: set[str] = set()
            # A parent's name is a prefix of its delegates', so sorted
            # order reaches every parent before its own delegates, and a
            # delegate swept here has no table left when its own turn as
            # a parent comes.
            for name in sorted(set(manifest["sessions"]) | set(record)):
                if name in swept:
                    continue
                try:
                    table = self._table_of(name)
                    if table is None:
                        continue
                    swept.update(table.sweep(idle=ttl, spare=spare))
                except Exception as e:  # noqa: BLE001
                    # A branch something still holds open refuses to
                    # delete. Not worth losing the rest of the sweep
                    # over; the next pass tries again.
                    log.info("sweep: %s's work was not swept (%s)", name, e)
            # Grandchildren with their parent: a delegate may delegate,
            # and the record that says whose those branches are goes
            # with the parent's.
            doomed: set[str] = set()
            for child in sorted(swept & set(record)):
                doomed.update(self.delegates_of(child, manifest))
            doomed = {d for d in doomed - swept if self._store.exists(d)}
            if doomed:
                self._delete_branches(doomed)
            gone = swept | doomed
            forgot = False
            for name in sorted(gone):
                if name not in record and name not in manifest["sessions"]:
                    continue  # a call's scratch session: nothing recorded
                record.pop(name, None)
                manifest["sessions"].pop(name, None)
                manifest["models"].pop(name, None)
                manifest["titles"].pop(name, None)
                manifest["created"].pop(name, None)
                # The transcript is the one thing a delegate owns
                # OUTSIDE its branch, so the branch deletion cannot take
                # it (see `delete`, which unlinks it for the same
                # reason).
                (self._store.path / "events" / f"{name}.jsonl").unlink(missing_ok=True)
                forgot = True
            if forgot:
                self._save_manifest(manifest)
            if gone:
                log.info("sweep: took %s", ", ".join(sorted(gone)))
            if forgot:
                self.sweep_dbs()
            return sorted(gone)

    def delegate_rows(self, name: str, *, unsaid: bool = False) -> list[dict]:
        """What ``name`` delegated, most recently dealt with first —
        the per-session listing the rail shows under the ⑂ badge.

        Each row is the child as ``name``'s call table records it and
        its latest run's row. A delegate the manifest records and the
        table does not (asked before the table kept delegates) says
        ``known: false``: its branch is still here, and nothing runs on
        it or sweeps it.

        A delegate an edit unsaid is left out, as the turns after the
        edited message are: the conversation that exists now never asked
        for it. ``unsaid=True`` keeps it, for the one reader that has to
        know what a name is even then (:meth:`delegate_of`).
        """
        manifest = self._manifest()
        record = manifest["delegates"]
        session = self._sessions.get(name)
        children, latest, found = self._delegates_in(name)
        # Answers still waiting in the inbox: not yet read by any turn.
        waiting: set[str] = set()
        if session is not None:
            waiting = {
                note.answer.branch
                for note in session.answers()
                if note.answer.branch is not None
            }
        ttl = self.delegate_ttl
        names = {child for child, entry in record.items() if entry["parent"] == name}
        # A run still on its way to `open_delegate` is in the table and
        # not yet in the record. It is out all the same, and the strip,
        # which refreshes on the ask, has to see it then.
        names |= {
            child
            for child, row in latest.items()
            if child not in record and row.running and child in children
        }
        rows = []
        for child_name in names:
            child = children.get(child_name)
            row = latest.get(child_name)
            if child is not None and child.unsaid and not unsaid:
                continue
            job = found.get(child_name)
            status = job.status if job is not None else "answered"
            running = status == "running"
            pinned = bool(child is not None and child.pinned)
            touched = job.touched if job is not None else _untracked_touched(row)
            rows.append(
                {
                    "name": child_name,
                    "status": status,
                    "known": child is not None,
                    "pinned": pinned,
                    "touched": touched,
                    # When the sweep may take it, if nobody deals with it
                    # first: None while it runs, once it is gone, when it
                    # is pinned, for one the table doesn't know, or with
                    # the sweep off.
                    "expires": (
                        touched + ttl
                        if ttl > 0
                        and child is not None
                        and not pinned
                        and not running
                        and status != "expired"
                        else None
                    ),
                    # What the strip above the composer shows while a
                    # delegate is out: what it was asked, how long it
                    # has been at it, whether its answer has reached
                    # this session yet, and the last thing it did.
                    "task": _clip(row.task, 400) if row is not None else None,
                    "started": row.started if row is not None else None,
                    "finished": row.finished if row is not None else None,
                    "delivered": not running and child_name not in waiting,
                    "step": self._last_step(child_name) if running else None,
                }
            )
        rows.sort(key=lambda r: (-r["touched"], r["name"]))
        return rows

    def _last_step(self, child: str) -> dict | None:
        """The last thing a running delegate did, from its live
        transcript: its latest tool call (arguments trimmed: the strip
        names the call, it does not show it), or that it is thinking or
        writing. None when its session is not open here."""
        session = self._sessions.get(child)
        if session is None:
            return None
        for event in reversed(session.snapshot()):
            kind = event.get("type")
            if kind == "tool_start":
                return {
                    "name": event.get("name"),
                    "args": _trim_args(event.get("args")),
                }
            if kind == "thinking":
                return {"thinking": True}
            if kind == "text":
                return {"writing": True}
            if kind in ("user", "wake"):
                return None
        return None

    def delegate_of(self, name: str) -> dict | None:
        """The row ``name``'s parent sees for it, with the parent named
        — ``None`` for a session nobody forked.

        One question for a shell that has only a name: is this
        somebody's delegate, whose, and what became of it. The row is
        the parent's listing's, so both agree about what they are
        looking at.
        """
        parent = self.parent_of(name)
        if parent is None:
            return None
        row = next(
            (r for r in self.delegate_rows(parent, unsaid=True) if r["name"] == name),
            None,
        )
        return {**row, "parent": parent} if row is not None else None

    def pin_delegate(self, parent: str, child: str, pinned: bool) -> dict:
        """Pin or unpin one delegate against the sweep; returns its row.
        ``KeyError`` for a name ``parent`` did not fork.

        The pin is the child's record in ``parent``'s call table: what
        the sweep reads, and what the agent's `sessions pin` sets too,
        so whichever came last stands. A delegate the table does not
        know keeps no pin, and nothing sweeps it either.
        """
        with self._lock:
            entry = self._manifest()["delegates"].get(child)
            if entry is None or entry["parent"] != parent:
                raise KeyError(child)
            try:
                table = self._table_of(parent)
                if table is not None:
                    table.pin(child, pinned=bool(pinned))
            except KeyError:
                log.info("delegates: %s has no record to pin", child)
        # the delegate's own view offers the pin even for one an edit
        # unsaid, so the row is read with those included
        return next(
            row
            for row in self.delegate_rows(parent, unsaid=True)
            if row["name"] == child
        )

    def stop_delegate_runs(self) -> list[str]:
        """Stop every delegate run in flight; returns the children
        stopped, sorted.

        Stopping, not waiting: each running job is cancelled through
        the helper that asked for it, which cancels its task, and this
        returns at once. Each stopped run's row puts its end note,
        saying it was stopped, so the session that asked hears of it
        after the restart. The flag goes up first, under the lock, so a
        run that starts after this has read the tables answers at once
        instead of starting a turn (see ``StudioRunner.run``).
        """
        with self._lock:
            self._stopping = True
            helpers = [
                s.delegates for s in self._sessions.values() if s.delegates is not None
            ]
        stopped: list[str] = []
        for helper in helpers:
            try:
                running = [job for job in helper.list() if job.status == "running"]
            except Exception:  # noqa: BLE001 - a closed helper runs nothing
                continue
            for job in running:
                try:
                    helper.cancel(job.name)
                except Exception as e:  # noqa: BLE001 - the rest still stop
                    log.info("delegates: %s could not be stopped (%s)", job.name, e)
                    continue
                stopped.append(job.name)
        return sorted(stopped)


def _untracked_touched(row: Any) -> float:
    """When a delegate its parent's table keeps no record of was last
    dealt with: the end of its latest run, or its start. One the table
    knows reads its job's ``touched``, which is what the sweep counts
    from; this one is never swept. It reads ``answered``: it was asked,
    and its branch is here."""
    if row is None:
        return 0.0
    return float(row.finished if row.finished is not None else row.started)
