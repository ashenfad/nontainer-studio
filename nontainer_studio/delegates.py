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
  with the same app-db policy, and the same agent. The one thing a
  delegate needs that a new session does not is the parent's live app
  state, and it gets it by REFERENCE: the child's row names the
  parent's db file, so a delegate writes to the store its parent is
  looking at rather than to a copy of it, the way a real subagent
  does.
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
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from nontainer import Answer, conversation
from nontainer.sessions import Sessions, auntil_settled, render_answer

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
            f"alone. Nothing you write reaches `{source}` or `{parent}` "
            "unless one merges your branch, and nothing either does from "
            f"here reaches you. Your reply is the whole of what `{parent}` "
            "reads back, so answer with what you did and what you found.\n\n"
        )
    return (
        f"[delegated by session `{parent}`{at} — this is the studio's "
        "delegation mechanism speaking, not the person at the keyboard]\n"
        f"Your workspace is a fork of `{parent}`{at}: its files and its "
        "cache, on a branch that is yours alone. Nothing you write "
        f"reaches `{parent}` unless it merges your branch, and nothing it "
        "does from here reaches you. Your reply is the whole of what it "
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


def shared_db(parent: str) -> str:
    """What a delegate's ``db`` is.

    The child's row names its parent's db file (see
    :meth:`DelegationMixin.open_delegate`), so the store is the one the
    parent is looking at. A delegate that tried an endpoint with
    ``ws-curl`` wrote a row the parent then found on its leaderboard:
    said here, it tests against ``testdb`` instead.
    """
    return (
        f"Your `db` is `{parent}`'s own store, not a copy: a row you write "
        f"there is a row `{parent}` reads. Test with `testdb`: "
        "`call(..., db=testdb)` in a test; for test_app with "
        '`bind={"db": "testdb"}` and `ws-curl --bind db=testdb`, '
        "`testdb.reset(copy=True)` first gives it the live data. Unbound, "
        "test_app and ws-curl write into that store, and nothing you write "
        "there is yours to delete.\n\n"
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
        + shared_db(parent)
        + "The task follows.\n\n"
    )


ORPHAN_VERSIONING = (
    "Its branch is still here, exactly as it left it: `ws-git diff {name}` "
    "reads it, `ws-git merge {name}` takes all of it, `ws-git checkout "
    "{name} -- <paths>` takes some.\n"
)


def orphan_message(name: str, *, versioning: bool) -> str:
    """A delegate whose answer a restart took, as the session that
    asked reads it.

    Only a delegate asked before the studio stored its ledgers has no
    job: its job table lived in the process, so the restart since kept
    the record and the branch and took every answer nobody had
    collected. The session that asked would otherwise never hear of it
    again — its helper lists no job, so `sessions list` says there are
    no delegated jobs over a branch sitting in the store.

    Named as mechanism for the reason every other delegation message
    is: it arrives in the slot a person's message occupies. The way
    forward is a fresh ask, because `resume` continues a job and the
    job is what went.
    """
    return (
        f"[delegate `{name}` — the studio's delegation mechanism speaking, "
        "not the person at the keyboard. You asked this delegate before the "
        "studio restarted, and no answer of its was ever recorded here, so "
        "the task it was given is outstanding.]\n"
        + (ORPHAN_VERSIONING.format(name=name) if versioning else "")
        + "To put the task to a delegate again, ask afresh with `sessions "
        "ask`: `resume` continues a job, and the job is what the restart "
        "took."
    )


def cut_message(name: str, *, versioning: bool) -> str:
    """A delegate the studio's shutdown stopped mid-run, as the session
    that asked reads it after the restart.

    A shutdown cancels every run in flight, and a cancelled job
    delivers nothing, so without this the session would never hear that
    the task is outstanding. The job is kept in the session's stored
    ledger, so a resume continues the delegate where it stopped.
    """
    return (
        f"[delegate `{name}` — the studio's delegation mechanism speaking, "
        "not the person at the keyboard. The studio shut down while this "
        "delegate was still working, which stopped it before it answered, "
        "so the task it was given is outstanding.]\n"
        + (ORPHAN_VERSIONING.format(name=name) if versioning else "")
        + "To have it carry on, give it the task again with `sessions ask` "
        f'and `resume="{name}"`: it keeps its conversation and its branch.'
    )


def parted_message(name: str, *, versioning: bool) -> str:
    """The `sessions` tool's answer to a resume of ``name``, a delegate
    whose job is gone.

    A resume continues a job. Jobs are kept in the asking session's
    stored ledger, but a delegate asked before the studio stored its
    ledgers had its job only in the process, and lost it when the
    session that asked closed. nontainer then finds no job of that name
    and says only that, while the delegate is still recorded and its
    branch still there, and a model told only "no job named" concludes
    it never existed.
    """
    return (
        f"sessions resume: `{name}` can't be resumed, because its job is "
        "gone. A resume continues a job, and this delegate was asked before "
        "the studio kept delegates' jobs in the store, so its job ended when "
        "the session that asked for it closed.\n"
        + (ORPHAN_VERSIONING.format(name=name) if versioning else "")
        + "To put more work to a delegate, ask afresh with `sessions ask`."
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

    ``started`` is what names the answer. A delegate given a second
    task answers again under the same name, so the delivery record
    (``Session.answered_delegates``) tells two answers apart by the run
    that wrote each, and a card shows how long that run took rather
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
    back. ``ask`` with ``wait`` and ``result`` return one, and the
    `sessions` tool returns it to the model as the call's result, which
    delivers it as surely as a turn that collects it once the run has
    the result."""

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

    def result(self, name: str) -> Answer:
        answer = self._helper.result(name)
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

    Built per parent because the answer's frame is per parent: the
    header names the session that asked, and the child's row names
    that session's db file, so what the delegate writes lands in the
    store its parent is looking at.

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
        source = self._fork_source(session)
        # Asked again (a resume), so part of the conversation again,
        # whatever an earlier edit unsaid.
        await _on_thread(lambda: registry.reinstate_delegate(parent, session))
        child = await _on_thread(
            lambda: registry.open_delegate(parent, session, source=source),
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
            inherited=owner is not None,
            inherited_from=owner,
            source=self._fork_source(child.name),
        )

    def _fork_source(self, name: str) -> str | None:
        """Where ``name`` was forked when it was not the parent: the
        session of a ``session@commit``, or the word the ask gave (a
        session or a store tag). ``None`` for a fork of the parent.

        nontainer records the job, origin and all, before it hands the
        run over, so the parent's job table already holds it here.
        """
        job = self._registry._live_jobs().get(name)
        origin = getattr(job, "origin", None)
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

        The registry goes with it, as it does from the routes. A
        delegate may delegate, and what its own job table knows about
        those — when each was last dealt with, which ones it kept —
        lives only in that table until a turn writes it down. This
        runner releases the child the moment it answers, and the table
        goes with it, so a turn run without the registry loses a keep
        the delegate asked for and the branch is swept from under it.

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


class _NoRuns:
    """The runner of a helper built only to read and change a ledger
    (``DelegationMixin._helper_of``): it is never asked to run anything."""

    def run(self, session: str, task: str, *, budget: Any = None) -> str:
        raise RuntimeError(
            f"a helper built to sweep or keep runs nothing (asked to run {session!r})"
        )


class DelegationMixin:
    """Delegates as the registry keeps them, as part of ``Registry``:
    who forked whom, how deep, retention and the sweep, the live job
    tables, the runs a shutdown stops, and whether an answer may wake a
    session.

    A mixin over the registry's state (``_lock``, ``_store``,
    ``_sessions``, ``_stopping``) and its
    manifest methods, which ``Registry`` brings.
    """

    @property
    def delegate_ttl(self) -> float:
        """The retention TTL in SECONDS, which is what sweeps take.
        The setting is hours because that is the unit the decision is
        made in; 0 means no sweep."""
        return self.delegate_ttl_hours * 3600

    def set_wake_hook(self, hook: "Callable[[str], None] | None") -> None:
        """Install what is called with a session's name when one of its
        delegates answers, or None to remove it. The server installs one
        that wakes the session if it is idle (see ``turns``). Called on
        the delegate's worker thread, so a hook hands the name over to
        wherever it does its work rather than doing it there."""
        self._wake_hook = hook

    def parted_from_job(self, owner: str, delegates: Any, target: str) -> str | None:
        """What a resume of ``target`` gets when its job is gone
        (:func:`parted_message`): one of ``owner``'s delegates the studio
        recorded, which its helper holds no job for. ``None`` for any
        other name, which nontainer answers itself."""
        target = target.strip()
        if not target or delegates is None:
            return None
        full = target if target.startswith(f"{owner}.") else f"{owner}.{target}"
        if any(job.name == full for job in delegates.list()):
            return None
        entry = self._manifest()["delegates"].get(full)
        if entry is None or entry.get("parent") != owner:
            return None
        session = self.get(owner)
        return parted_message(full, versioning=bool(session and session.wsgit))

    def answers_returned(self, owner: str, result: str, answers: list[Answer]) -> None:
        """``answers``, which ``owner``'s `sessions` tool is returning
        to the model as ``result``. Held on the session until the run
        reports the call ended, and then recorded as delivered (see
        ``turns._follow_run``): the record is the transcript's
        `delegate` event, as for every other delivery, and without one
        an answer still counts as unread, so a woken turn would hand
        the model an answer it already has."""
        session = self.get(owner)
        if session is None or session.delegates is None:
            return
        jobs = {job.name: job for job in session.delegates.list()}
        session.hold_returned(
            result,
            [
                (jobs[answer.branch], answer)
                for answer in answers
                if answer.branch in jobs
            ],
        )

    def _answer_landed(self, parent: str) -> None:
        """nontainer's ``on_answer`` for ``parent``'s delegates. Never
        raises: the answer is recorded either way."""
        hook = self._wake_hook
        if hook is None:
            return
        try:
            hook(parent)
        except Exception:  # noqa: BLE001 - e.g. a loop that has closed
            log.warning("waking %s for an answer failed", parent, exc_info=True)

    def may_wake(self, session: Session) -> bool:
        """Whether what came back while ``session`` was idle should start
        a turn on it: delegates' answers, or reports on calls it left
        running (``Session.reports``).

        Yes when one of those is waiting to be delivered, the session's
        last turn was not stopped or errored, the wake budget the human
        last refilled is not spent, and the session is one a human
        started. A delegate is excluded: its runner already drives its
        turns to a reply, and a turn woken under it would run outside
        that budget. Cheap checks first: this is asked of every live
        session about once a second.
        """
        if not session.wake_ok or session.wakes_left <= 0:
            return False
        answered = session.delegates is not None and session.answered_delegates()
        if not answered and not session.reports():
            return False
        return not self.is_delegate(session.name)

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

    def open_delegate(
        self, parent: str, name: str, *, source: str | None = None
    ) -> Session:
        """Assemble a session over a branch ``ws.fork`` already made.

        A fork is a BRANCH. A branch is not a model, a toolkit, a python
        config or an app db, and a delegate needs all four to be an
        agent at all — so the child is opened the way every other
        session is, and gets what every other session gets.

        The exception is the app db, which the fork does not carry: it
        is live external state that never versions. The child's row
        NAMES the parent's file instead of getting a copy of it — `db`
        stands in for a production store, and a delegate sent to work
        on an app writes to the store its parent is looking at, the way
        a real subagent does.

        This is also the one moment the studio knows both halves of
        ``child -> parent``, so it is where that is written down, with
        the clock retention runs on: a delegate has been dealt with as
        of the moment it was asked for, and the record is what still
        says so after the restart that takes the job table away. Only
        what is written down is a delegate: the naming convention says
        who asked, the record says who OWNS, and a branch the helper
        forked whose run never reached here has neither a record nor a
        session row — it is a branch in the store that nothing lists,
        that no parent's deletion takes with it, and that becomes an
        ordinary session if a later ``open`` is ever asked for its name.
        """
        with self._lock:
            manifest = self._manifest()
            now = time.time()
            manifest["delegates"][name] = {
                "parent": parent,
                "touched": now,
                "kept": None,  # nobody has said; the job table answers
                # when it was asked for, which an edit compares with the
                # message it rewinds to (see `undo_delegates_since`)
                "asked": now,
            }
            if source:
                # forked from another session's state: what `others`
                # says a session asked, so a session whose title echoes
                # the one it asked is not taken for the one that did it
                manifest["delegates"][name]["from"] = source
            # A run that waited in the queue while an edit unsaid its
            # ask: its record is born undone, as the edit recorded it.
            owner = self._sessions.get(parent)
            if owner is not None and name in owner.undone_delegates:
                manifest["delegates"][name]["undone"] = True
            self._save_manifest(manifest)
            # The row before the open that reads it: `open` builds the
            # child's python config over the file its row names.
            self._record(name, db=self._db_of(parent, manifest))
        try:
            # minting: the record above is this call's own doing, and
            # the branch is the fork that brought us here.
            return self.open(name, minting=True)
        except BaseException:
            # An unopened name whose record stayed would hide a session
            # that does not exist from a rail that never showed it, and
            # would put it on the parent's deletion list.
            with self._lock:
                self._unrecord(name)
            raise

    def _freshest(self, entry: dict, job: Any) -> tuple[float, bool]:
        """``(touched, kept)`` for a record and the live job that may
        know more than it.

        ``touched`` is the later of the two: both sides move it when
        they deal with the delegate, and a delegate is as recent as the
        most recent thing anybody did with it.

        ``kept`` is the job's whenever there is a job. Its parent's
        ledger is kept in the store, so the flag outlives a restart, and
        every keep writes it: the agent's `sessions keep`, and the
        human's keep and un-keep through the parent's helper (see
        :meth:`keep_delegate`), so whichever came last is what it says.
        The record's flag answers for a delegate no ledger holds: one
        asked before the studio stored its ledgers.
        """
        touched, kept = entry["touched"], entry["kept"]
        if job is not None:
            touched = max(touched, float(getattr(job, "touched", 0.0) or 0.0))
            kept = getattr(job, "kept", False)
        return touched, bool(kept)

    def _live_jobs(self) -> dict[str, Any]:
        """Every job a live session's helper still holds, by child name.

        A closed or broken helper contributes nothing rather than
        failing the caller: what it knew is in the manifest, which is
        exactly the case these readers are written for.
        """
        jobs: dict[str, Any] = {}
        for session in list(self._sessions.values()):
            if session.delegates is None:
                continue
            try:
                for job in session.delegates.list():
                    jobs[job.name] = job
            except Exception:  # noqa: BLE001 - the record answers instead
                continue
        return jobs

    def snapshot_delegates(self, name: str) -> None:
        """Copy what a live session's job table says about its
        delegates into the manifest.

        ``Job.touched`` and ``Job.kept`` are what retention is measured
        on. The parent's ledger keeps them, and the record mirrors them
        so that what the rail and the sweep read about a closed
        session's delegates agrees with the ledger without opening it.
        Cheap — one ``list()`` and a manifest write only when something
        actually moved — so it runs at the end of every turn and after a
        delivery, which is when the studio has just dealt with these
        jobs.
        """
        session = self._sessions.get(name)
        if session is None or session.delegates is None:
            return
        try:
            jobs = session.delegates.list()
        except Exception:  # noqa: BLE001 - a closed helper has nothing to say
            return
        with self._lock:
            manifest = self._manifest()
            record = manifest["delegates"]
            changed = False
            for job in jobs:
                entry = record.get(job.name)
                # Only what this session is recorded as owning: a branch
                # the helper forked whose open never reached the record
                # is not a delegate (see `open_delegate`).
                if entry is None or entry["parent"] != name:
                    continue
                touched, kept = self._freshest(entry, job)
                if (touched, kept) == (entry["touched"], entry["kept"]):
                    continue
                record[job.name] = {**entry, "touched": touched, "kept": kept}
                changed = True
            if changed:
                self._save_manifest(manifest)

    def sweep_delegates(self, now: float | None = None) -> list[str]:
        """Delete the branches of delegates nobody has dealt with
        inside the TTL, and return what went, sorted.

        The rule is decided HERE, once for every recorded delegate, and
        each parent's helper carries it out over that parent's stored
        ledger: an open session's own helper, and for a closed one a
        helper built for the sweep (:meth:`_helper_of`), so the job reads
        `expired` in its ledger rather than holding an answer about a
        branch that is gone. A helper's sweep adds nontainer's own rule
        (a run in flight, a keep, an answer a turn is reading right
        now), and leaves alone everything the studio spares, passed to
        it as ``spare``.

        What the studio spares: a kept delegate; one dealt with inside
        the TTL; one this registry still holds open, since deleting the
        branch under a live workspace would leave it reading a head
        nothing reaches and failing its next commit; and one whose
        subtree holds either — a delegate's own delegates are taken
        with it, so one of them being kept or open leaves the whole
        subtree standing rather than deleting around it.

        A delegate no ledger holds, one asked before the studio stored
        its ledgers, is deleted through the store directly, by the same
        rule.

        A swept name leaves the record and the session rows with its
        branch, which is what lets :meth:`sweep_dbs` collect a db
        nothing names any more. The agent's chat record needs no
        deletion of its own: the conversation lives in the branch.

        ``0`` hours disables it. Runs when the registry opens and on
        the server's timer, and nowhere else — an ask or a list that
        swept would make one delegate's retention depend on how often
        another is asked for.
        """
        ttl = self.delegate_ttl
        if ttl <= 0:
            return []
        now = time.time() if now is None else now
        # One critical section for the whole sweep: what is held is read
        # off the record and the open sessions, and a sweep that let
        # either move between deciding and deleting would spare the
        # wrong subtree. The lock is reentrant, so the store deletions
        # underneath may reach back through `workspace_for`.
        with self._lock:
            manifest = self._manifest()
            record = manifest["delegates"]
            live = self._live_jobs()

            def spared(child: str) -> bool:
                touched, kept = self._freshest(record[child], live.get(child))
                return (
                    kept
                    or touched > now - ttl
                    or child in self._sessions
                    or bool(self._held(child, manifest, live))
                )

            spare = {child for child in record if spared(child)}
            swept: set[str] = set()
            # Delegates some ledger has a job for, and parents whose
            # ledger could not be read: neither is the store's to delete.
            known: set[str] = set()
            unread: set[str] = set()
            # A parent's name is a prefix of its delegates', so sorted
            # order reaches every parent before its own delegates, and a
            # delegate swept here has no branch left to build a helper on
            # when its own turn as a parent comes.
            for parent in sorted({entry["parent"] for entry in record.values()}):
                children = {c for c, e in record.items() if e["parent"] == parent}
                if children <= spare:
                    continue  # nothing of this parent's can go
                try:
                    with self._helper_of(parent) as helper:
                        if helper is None:
                            continue
                        known.update(
                            job.name for job in helper.list() if job.status != "expired"
                        )
                        swept.update(helper.sweep(ttl, spare=sorted(children & spare)))
                except Exception as e:  # noqa: BLE001
                    # A branch something still holds open refuses to
                    # delete, and a closed helper raises outright.
                    # Neither is worth losing the rest of the sweep
                    # over; the next pass tries again.
                    unread.add(parent)
                    log.info("delegates: %s's own jobs were not swept (%s)", parent, e)
            candidates = {
                child
                for child, entry in record.items()
                if child not in swept | known | spare and entry["parent"] not in unread
            }
            doomed: set[str] = set()
            for child in sorted(candidates | swept):
                # Grandchildren first: a delegate may delegate, and the
                # record that says whose those branches are goes with
                # the parent's.
                subtree = self.delegates_of(child, manifest)
                held = self._held(child, manifest, live)
                if held:
                    log.info(
                        "delegates: leaving the subtree under %s — %s is kept or "
                        "still open",
                        child,
                        ", ".join(held),
                    )
                    continue
                doomed.update(subtree)
                if child in candidates:
                    doomed.add(child)
            doomed -= swept
            if doomed:
                self._delete_branches(doomed)
            gone = swept | doomed
            for name in sorted(gone):
                record.pop(name, None)
                manifest["sessions"].pop(name, None)
                manifest["models"].pop(name, None)
                manifest["titles"].pop(name, None)
                manifest["created"].pop(name, None)
                manifest["unsaid_calls"].pop(name, None)
                # The transcript is the one thing a delegate owns
                # OUTSIDE its branch, so the branch deletion cannot take
                # it (see `delete`, which unlinks it for the same
                # reason).
                (self._store.path / "events" / f"{name}.jsonl").unlink(missing_ok=True)
            if gone:
                self._save_manifest(manifest)
                log.info("delegates: swept %s", ", ".join(sorted(gone)))
                self.sweep_dbs()
            return sorted(gone)

    def _held(self, name: str, manifest: dict, live: dict) -> list[str]:
        """Branches under ``name`` that must stand: kept, or held open
        by this registry. Caller holds ``_lock``.

        The subtree goes with its root, so this is what decides whether
        the root goes at all. An OPEN branch is in here for the same
        reason a kept one is, plus a harder one: a handle pins its
        branch, and asking the store to delete it raises in the middle
        of a sweep that had other branches to take.
        """
        return sorted(
            child
            for child in self.delegates_of(name, manifest)
            if child in self._sessions
            or self._freshest(manifest["delegates"][child], live.get(child))[1]
        )

    @contextmanager
    def _helper_of(self, parent: str) -> Iterator[Any]:
        """``parent``'s delegation helper, over its stored ledger: the
        live one when the session is open, otherwise one built for this
        call and closed after it. ``None`` when there is none: a session
        open without a helper, or a branch that is gone, whose ledger
        went with it.

        A built helper runs nothing. It is for the verbs that only read
        and change the ledger (``list``, ``keep``, ``sweep``), so a bare
        workspace on the parent's branch is enough: the helper needs the
        session's name and its store, and writes nothing to the branch.
        """
        session = self._sessions.get(parent)
        if session is not None:
            yield session.delegates
            return
        if not self._store.exists(parent):
            yield None
            return
        ws = self._store.open(parent)
        try:
            helper = Sessions(ws, _NoRuns(), ledger=self._store.ledger(parent))
            try:
                yield helper
            finally:
                helper.close()
        finally:
            ws.close()

    def undo_delegates_since(self, session: "Session", since: float) -> list[str]:
        """Unsay the delegates ``session`` asked for at or after
        ``since``; returns their names, sorted.

        The other half of an edit. Rewinding to a message puts the
        files and the conversation back to before it, and a delegate
        asked for after it belongs to the conversation that was unsaid:
        delivering its answer would hand the new turn a reply to a task
        nobody in it gave, and a running one would wake the session to
        do it. So each is recorded as undone, which every reader of
        delegates honours (it is delivered nowhere and listed nowhere),
        and a running one is cancelled, so its answer is discarded when
        it lands. Nothing is deleted: its branch stays, and ages out
        like any other.

        When a delegate was asked for is its record's ``asked``, or for
        a record written before that was kept, its live job's start.
        One with neither is left alone: what cannot be placed after the
        message is not unsaid. A job asked for whose run has not started
        yet has no record at all (the run writes it), so live jobs are
        read too; the record its run writes later says undone as well
        (see :meth:`open_delegate`).
        """
        live: dict[str, Any] = {}
        if session.delegates is not None:
            try:
                live = {job.name: job for job in session.delegates.list()}
            except Exception:  # noqa: BLE001 - the record answers instead
                live = {}
        undone: list[str] = []
        with self._lock:
            manifest = self._manifest()
            record = manifest["delegates"]
            for child, entry in record.items():
                if entry["parent"] != session.name or entry.get("undone"):
                    continue
                job = live.get(child)
                asked = entry.get("asked")
                if asked is None and job is not None:
                    asked = job.started
                if asked is None or asked < since:
                    continue
                entry["undone"] = True
                undone.append(child)
            if undone:
                self._save_manifest(manifest)
            # asked for, and queued behind other runs: no record yet
            undone += [
                name
                for name, job in live.items()
                if name not in record
                and name not in session.undone_delegates
                and job.started is not None
                and job.started >= since
            ]
        for child in undone:
            session.undone_delegates.add(child)
            if session.delegates is not None:
                try:
                    session.delegates.cancel(child)  # a no-op once it answered
                except Exception:  # noqa: BLE001 - undone either way
                    pass
        if undone:
            log.info("delegates: an edit of %s unsaid %s", session.name, undone)
        return sorted(undone)

    def reinstate_delegate(self, parent: str, child: str) -> None:
        """Make ``child`` part of ``parent``'s conversation again: it
        has been asked for again, which a resume is, so what an earlier
        edit unsaid no longer holds."""
        with self._lock:
            manifest = self._manifest()
            entry = manifest["delegates"].get(child)
            if entry is None or not entry.get("undone"):
                return
            entry["undone"] = False
            self._save_manifest(manifest)
        session = self._sessions.get(parent)
        if session is not None:
            session.undone_delegates.discard(child)

    def delegate_rows(self, name: str, *, undone: bool = False) -> list[dict]:
        """What ``name`` delegated, most recently dealt with first —
        the per-session listing the rail shows under the ⑂ badge.

        ``status`` is the live job's where a table holds one. Where
        none does the row says ``known: false`` and reads as
        ``answered``: the job table did not survive a restart, and what
        is left is what the record knows — a delegate that was asked
        for, whose branch is still here, and which is therefore not
        running and not swept. ``touched`` and ``kept`` come from
        whichever side was told last, so the rail agrees with the sweep
        about what it is looking at.

        A delegate an edit unsaid is left out, as the turns after the
        edited message are: the conversation that exists now never asked
        for it. ``undone=True`` keeps it, for the one reader that has to
        know what a name is even then (:meth:`delegate_of`).
        """
        manifest = self._manifest()
        session = self._sessions.get(name)
        live: dict[str, Any] = {}
        if session is not None and session.delegates is not None:
            try:
                live = {job.name: job for job in session.delegates.list()}
            except Exception:  # noqa: BLE001 - the record answers instead
                live = {}
        # What a turn could still deliver: the session's own rule, so a
        # cancelled or swept job, which has no answer to deliver, never
        # reads as waiting for one.
        undelivered: set[str] = set()
        if session is not None:
            undelivered = {job.name for job in session.answered_delegates()}
        ttl = self.delegate_ttl
        entries = {
            child: entry
            for child, entry in manifest["delegates"].items()
            if entry["parent"] == name and (undone or not entry.get("undone"))
        }
        # A run still on its way to `open_delegate` has a job and no
        # record yet. It is out all the same, and the strip, which
        # refreshes on the ask, has to see it then: nothing tells it
        # again before the answer, and an answer that waits for the
        # human sends nothing at all.
        recorded = manifest["delegates"]
        unsaid = session.undone_delegates if session is not None else set()
        for child, job in live.items():
            if child in recorded or child in unsaid or job.status != "running":
                continue
            entries[child] = {"touched": job.started, "kept": None}
        rows = []
        for child, entry in entries.items():
            job = live.get(child)
            touched, kept = self._freshest(entry, job)
            running = job is not None and job.status == "running"
            status = job.status if job is not None else "answered"
            rows.append(
                {
                    "name": child,
                    "status": status,
                    "known": job is not None,
                    "kept": kept,
                    "touched": touched,
                    # When the sweep may take it, if nobody deals with it
                    # first: None while it runs, once it is gone, when it
                    # is kept, or with the sweep off.
                    "expires": (
                        touched + ttl
                        if ttl > 0 and not kept and not running and status != "expired"
                        else None
                    ),
                    # What the strip above the composer shows while a
                    # delegate is out: what it was asked, how long it
                    # has been at it, whether its answer has reached
                    # this session yet, and the last thing it did.
                    "task": _clip(job.task, 400) if job is not None else None,
                    "started": job.started if job is not None else None,
                    "finished": job.finished if job is not None else None,
                    "delivered": not running and child not in undelivered,
                    "step": self._last_step(child) if running else None,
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

    def orphaned_delegates(self, session: Session) -> list[str]:
        """Delegates of ``session`` that no job table remembers and no
        turn has mentioned yet, sorted — the ones a restart parted
        from their answers.

        Jobs are kept in the session's stored ledger, so this is only
        ever a delegate asked before the studio stored its ledgers: its
        job lived in the process, and the restart since kept the record
        of who forked whom and the branch, and took every answer nobody
        had collected. Nothing else would ever say so: the session's
        helper lists no job, so `sessions list` reads "no delegated
        jobs yet" over a branch that is sitting in the store and a
        drill-down that still lists it.

        A swept delegate is none of these — its branch is gone, so
        there is nothing to point the session at. Neither is one the
        transcript already shows, and reading delivery off the
        transcript is what makes the note arrive once: a restart that
        replays the transcript finds it delivered, and a rewind that
        unsays it makes the next turn carry it again.
        """
        if session.delegates is None:
            return []
        try:
            live = {job.name for job in session.delegates.list()}
        except Exception:  # noqa: BLE001 - a closed helper remembers nothing
            live = set()
        record = self._manifest()["delegates"]
        parted = [
            child
            for child, entry in record.items()
            if entry["parent"] == session.name
            and not entry.get("undone")
            and child not in live
            and self._store.exists(child)
        ]
        return sorted(session.undelivered(parted))

    def cut_delegates(self, session: Session) -> list:
        """Jobs of ``session`` the studio's shutdown stopped mid-run,
        whose stop no turn has mentioned yet, sorted by name.

        A shutdown cancels every run in flight, and a cancelled job
        delivers nothing, so the session that asked would never hear
        that its task is outstanding: the job outlives the restart in
        its stored ledger, reading `cancelled`. :meth:`stop_delegate_runs`
        writes down which run it stopped, and the next turn names it
        once. Read per run, as answers are, so a delegate resumed and
        stopped again is named again. A job whose cancel kept an earlier
        answer is not named here: that answer is delivered, and says the
        run after it was cancelled.
        """
        if session.delegates is None:
            return []
        try:
            jobs = session.delegates.list()
        except Exception:  # noqa: BLE001 - a closed helper remembers nothing
            return []
        record = self._manifest()["delegates"]
        cut = [
            job
            for job in jobs
            if job.status == "cancelled"
            and not job.answer_kept
            and job.name in record
            and record[job.name].get("cut") == job.started
            and not record[job.name].get("undone")
        ]
        return sorted(
            (job for job in cut if not session.shows_answer(job)),
            key=lambda job: job.name,
        )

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
            (r for r in self.delegate_rows(parent, undone=True) if r["name"] == name),
            None,
        )
        return {**row, "parent": parent} if row is not None else None

    def keep_delegate(self, parent: str, child: str, kept: bool) -> dict:
        """Flag or unflag one delegate against the sweep; returns its
        row. ``KeyError`` for a name ``parent`` did not fork.

        The flag is the job's, in ``parent``'s stored ledger: it is what
        nontainer's sweep reads, and the agent's `sessions keep` sets
        the same one, so whichever came last stands. A closed parent's
        ledger is reached through a helper built for the call (see
        :meth:`_helper_of`). The record is written too, stamped as dealt
        with now: it answers for a delegate no ledger holds, one asked
        before the studio stored its ledgers.
        """
        with self._lock:
            entry = self._manifest()["delegates"].get(child)
            if entry is None or entry["parent"] != parent:
                raise KeyError(child)
            try:
                with self._helper_of(parent) as helper:
                    if helper is not None and any(
                        job.name == child for job in helper.list()
                    ):
                        helper.keep(child, kept=bool(kept))
            except Exception as e:  # noqa: BLE001
                # An expired job: the record below still answers, and a
                # branch that is already gone is not something a flag
                # can bring back.
                log.info("delegates: %s's flag was not changed (%s)", child, e)
            manifest = self._manifest()
            manifest["delegates"][child] = {
                **manifest["delegates"][child],
                "touched": time.time(),
                "kept": bool(kept),
            }
            self._save_manifest(manifest)
        # the delegate's own view offers keep even for one an edit
        # unsaid, so the row is read with those included
        return next(
            row
            for row in self.delegate_rows(parent, undone=True)
            if row["name"] == child
        )

    def stop_delegate_runs(self) -> list[str]:
        """Stop every delegate run in flight; returns the children
        stopped, sorted.

        Stopping, not waiting: each running job is cancelled through
        the helper that asked for it, which cancels its task, and this
        returns at once. What waits is whoever closes the helpers
        afterwards, and by then the turns are unwinding rather than
        starting their next one. The flag goes up first, under the
        lock, so a run that starts after this has read the tables
        answers at once instead of starting a turn (see
        ``StudioRunner.run``).
        """
        with self._lock:
            self._stopping = True
            helpers = [
                s.delegates for s in self._sessions.values() if s.delegates is not None
            ]
        cut: dict[str, float] = {}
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
                cut[job.name] = job.started
        self._note_cut(cut)
        return sorted(cut)

    def _note_cut(self, cut: dict[str, float]) -> None:
        """Write down which run of each delegate a shutdown stopped, by
        when it started (see :meth:`cut_delegates`). Never raises: the
        runs are stopped either way, and a record that could not be
        written costs only the note after the restart."""
        if not cut:
            return
        try:
            with self._lock:
                manifest = self._manifest()
                record = manifest["delegates"]
                named = [name for name in cut if name in record]
                for name in named:
                    record[name] = {**record[name], "cut": float(cut[name])}
                if named:
                    self._save_manifest(manifest)
        except Exception:  # noqa: BLE001
            log.warning(
                "delegates: the runs a shutdown stopped were not recorded",
                exc_info=True,
            )
