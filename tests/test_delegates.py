"""Delegation: the studio's SessionRunner over a forked session.

Real everything below the model — the registry, the fork, agno's run
loop, WorkspaceTools, the workspace — with the scripted DummyModel
standing in for the LLM, so a delegate's `!tool` directives execute for
real against its own branch.
"""

import asyncio
import json
import shlex
import threading
import time

import loops
import pytest
import stuck
from nontainer import conversation
from nontainer.planes import LEGACY_RUN_PREFIX, LEGACY_SESSION_KEY
from nontainer.sessions import Sessions, Settled

from nontainer_studio import config, delegates, prompts, turns
from nontainer_studio import session as session_mod
from nontainer_studio import sessions as sessions_mod
from nontainer_studio import summaries as summaries_mod
from nontainer_studio.dummy import DummyModel

pytestmark = pytest.mark.usefixtures("loop")

WRITE_A_NOTE = (
    '!tool file_write {"path": "/workspace/from_delegate.md", '
    '"content": "delegate was here"}\n'
    "!text Wrote the note."
)


@pytest.fixture(autouse=True)
def delegation_on(monkeypatch):
    """Both agent-facing knobs on for this file.

    Delegation is what every test here is about, and `ws-git` is how a
    delegate's work comes back — neither is given to an agent unless the
    studio is told to. The default (both off) is asserted in
    test_server.py, beside the primer it shapes.
    """
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "tool")
    monkeypatch.setenv("NONTAINER_STUDIO_WSGIT", "1")
    # And answers wait for the next turn, as they do with waking off:
    # a scripted delegate can finish before or after its parent's turn
    # ends, and a test about delivery must not depend on which. The
    # tests about waking turn it on themselves.
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", "0")


@pytest.fixture
def registry(tmp_path):
    reg = sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=tmp_path,
        default_model="dummy",
    )
    yield reg
    reg.close()


def _db_of(registry, name: str) -> str:
    """Where a session's db is: the manifest row says so."""
    return registry._manifest()["sessions"][name]["db"]


def _helper(registry, parent, runner):
    """A helper of the test's own over ``parent``'s call table and inbox,
    as the session's own is built."""
    return Sessions(
        parent.ws,
        runner,
        loop=registry.delegate_loop(),
        calls=parent.call_table,
        inbox=parent.inbox,
    )


def _delegate(registry, parent, task, **kw):
    """Ask, wait, answer — the blocking form, so a test is a straight line."""
    runner = delegates.StudioRunner(registry, parent.name, delegates.DELEGATE_TURNS)
    with _helper(registry, parent, runner) as helper:
        return helper.ask(task, wait=True, **kw)


def test_a_delegate_answers_and_leaves_its_work_on_its_own_branch(registry):
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)

    assert answer.status == "answered"
    assert answer.text == "Wrote the note."
    # scoped under the session that asked, and that IS the merge handle
    assert answer.branch.startswith("boss.")
    assert answer.ref.startswith(answer.branch + "@")
    assert "/workspace/from_delegate.md" in answer.changed["seed"]

    # nothing reached the parent: the work is a branch, and merging it
    # is the parent's own decision in the terminal
    assert not parent.ws.files.fs.exists("/workspace/from_delegate.md")
    child = registry.open(answer.branch)
    assert child.ws.files.fs.read("/workspace/from_delegate.md") == b"delegate was here"


def test_a_delegate_that_checked_its_work_after_committing_merges_cleanly(registry):
    """A delegate that commits its scene and then leaves a capture under
    app/screenshots (where test_app once wrote them) answers with its
    work alone: nothing is left "uncommitted", and the merge takes the
    scene and leaves the capture behind."""
    parent = registry.open("boss")
    scene = "/workspace/app/intro.html"
    shot = "/workspace/app/screenshots/intro-1.png"
    task = "\n".join(
        [
            "!tool file_write "
            + json.dumps({"path": scene, "content": "<p>intro</p>"}),
            "!tool terminal "
            + json.dumps({"command": "ws-git commit -m 'the intro scene'"}),
            "!tool file_write " + json.dumps({"path": shot, "content": "PNG"}),
            "!text Built and checked the intro.",
        ]
    )
    answer = _delegate(registry, parent, task)
    assert answer.status == "answered"
    assert answer.uncommitted is False
    assert answer.changed["seed"] == (scene,)

    merged = _turn(
        parent,
        "!tool terminal "
        + json.dumps({"command": f"ws-git merge {answer.branch}"})
        + "\n!text Merged the intro.",
    )
    assert "refuse" not in " ".join(_tool_results(merged, "terminal"))
    assert parent.ws.files.fs.read(scene) == b"<p>intro</p>"
    assert not parent.ws.files.fs.exists(shot)


def test_the_brief_says_everything_written_is_the_answer(registry):
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    child = registry.open(answer.branch)
    asked = next(e for e in child.events if e["type"] == "user")
    assert "Everything you write is your answer" in asked["text"]
    assert "screenshots" not in asked["text"]  # test_app writes none
    assert "left out" not in asked["text"]


def test_the_task_arrives_with_a_provenance_header(registry):
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)

    child = registry.open(answer.branch)
    asked = next(e for e in child.events if e["type"] == "user")
    assert asked["text"].startswith("[delegated by session `boss` at commit ")
    # mechanism, not the human principal
    assert "not the person at the keyboard" in asked["text"]
    # and the commit it names is the parent's own, not one of the fork's
    commit = asked["text"].split("at commit ")[1][:8]
    assert any(c.id.startswith(commit) for c in parent.ws.log(limit=4))
    # the task itself is intact underneath it
    assert asked["text"].endswith(WRITE_A_NOTE)


def test_the_brief_says_the_db_is_the_parents_store(registry):
    """A delegate's `db` is its parent's live store, so a `ws-curl`
    request that writes lands rows its parent reads; the brief says so
    and points it at `testdb`."""
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    child = registry.open(answer.branch)
    asked = next(e for e in child.events if e["type"] == "user")
    assert "Your `db` is `boss`'s live store" in asked["text"]
    assert "ws-curl --env test" in asked["text"]


def test_a_full_delegate_is_told_whose_conversation_it_opens_on(registry):
    """Forked with inherit="full", a delegate opens on its parent's
    conversation, a person's requests and the parent's replies. Its
    task says the principal changed before it says anything else."""
    parent = registry.open("boss")
    _turn(parent, "!text Noted.")  # a finished turn, so there is a conversation
    answer = _delegate(registry, parent, WRITE_A_NOTE, inherit="full")
    assert answer.status == "answered"
    child = registry.open(answer.branch)
    asked = [e for e in child.events if e["type"] == "user"][-1]
    assert "The conversation above is `boss`'s" in asked["text"]
    assert "Do not address the person" in asked["text"]
    assert asked["text"].endswith(WRITE_A_NOTE)


@pytest.mark.agno_only("the old plane is agno's conversation format")
def test_a_parent_still_on_the_old_plane_is_named_as_the_conversations_owner(
    registry,
):
    """A session last written before nontainer 0.9.0 keeps its
    conversation under ``__agno__/`` until its next turn. A full
    delegate forked from it reads that plane at the fork point, and is
    told whose conversation it opens on all the same."""
    parent = registry.open("boss")
    _turn(parent, "!text Noted.")
    kv = parent.ws.provider.kv
    index = conversation.index_of(parent.ws)
    record = conversation.read_record(kv, index)
    runs = conversation.read_runs(kv, index.runs, index)
    conversation.clear(kv)
    kv[LEGACY_SESSION_KEY] = dict(
        record, session_id=index.session, run_ids=list(index.runs)
    )
    for run_id, body in runs.items():
        kv[LEGACY_RUN_PREFIX + run_id] = body
    parent.ws.commit(info={"tool": "test"})
    assert conversation.index_of(parent.ws).legacy

    answer = _delegate(registry, parent, WRITE_A_NOTE, inherit="full")
    assert answer.status == "answered"
    child = registry.open(answer.branch)
    asked = [e for e in child.events if e["type"] == "user"][-1]
    assert "The conversation above is `boss`'s" in asked["text"]
    assert not conversation.index_of(child.ws).legacy


def test_a_full_delegate_forked_elsewhere_is_told_whose_conversation_it_is(
    registry,
):
    """With fork_from, the conversation a full delegate opens on is the
    fork point's session's, not the asking one's: the brief names that
    session as the owner and the asking one as the speaker."""
    maker = registry.open("maker")
    _turn(maker, "!text Built the dashboard.")
    builder = registry.open("builder")
    # through builder's own helper, as the tool asks: its job table is
    # where the runner reads which session the fork came from
    answer = builder.delegates.ask(
        WRITE_A_NOTE, fork_from=f"maker@{maker.ws.head}", inherit="full", wait=True
    )
    assert answer.status == "answered"
    child = registry.open(answer.branch)
    asked = [e for e in child.events if e["type"] == "user"][-1]
    assert "The conversation above is `maker`'s" in asked["text"]
    assert "You are a delegate of `builder`" in asked["text"]
    # session@commit names the session it is a commit of
    assert "Your workspace is a fork of `maker` at commit " in asked["text"]


def test_asking_another_session_by_name_reaches_the_agent_there(registry):
    """The tool's own spelling, end to end: `fork_from` the bare name
    and no `inherit`. The delegate opens on that session's
    conversation — the studio's tool leaves `inherit` unset, so
    nontainer's default for a fork from elsewhere applies."""
    maker = registry.open("maker")
    _turn(maker, "!text Built the dashboard.")
    builder = registry.open("builder")
    ask = {"action": "ask", "name": "q", "fork_from": "maker", "task": "!text Yes."}
    _answer_after_turn(builder, "!tool sessions " + json.dumps(ask) + "\n!text Asked.")

    child = registry.open("builder.q")
    texts = [e.get("text", "") for e in child.events if e["type"] == "user"]
    asked = next(t for t in texts if "The conversation above is `maker`'s" in t)
    # builder asked, and the files and the commit are maker's: a header
    # naming builder's commit told the delegate it held builder's tree
    head = maker.ws.head[:8]
    assert asked.startswith("[delegated by session `builder` — ")
    assert f"a fork of `maker` at commit {head}, not of `builder`" in asked


def test_a_fresh_delegate_is_not_told_about_a_conversation(registry):
    parent = registry.open("boss")
    _turn(parent, "!text Noted.")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    child = registry.open(answer.branch)
    asked = next(e for e in child.events if e["type"] == "user")
    assert "The conversation above" not in asked["text"]


def test_terminal_calendar_fork_reads_live_source_only(registry, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "terminal")
    source = registry.open("calendar")
    source.db.execute("CREATE TABLE events(title TEXT)")
    source.db.execute("INSERT INTO events VALUES ('Team sync'), ('Dentist')")
    asker = registry.open("planner")
    task = '!tool run_python {"code":"print(db.query(\'SELECT title FROM events\'))"}\n!text Read.'
    command = "ws-sessions ask --wait --name check --fork-from calendar " + shlex.quote(
        task
    )
    events = _turn(asker, _terminal(command))
    assert "Read." in _tool_results(events, "terminal")[0]
    child = registry.open("planner.check")
    result = _tool_results(child.events, "run_python")[0]
    assert "Team sync" in result and "Dentist" in result
    assert "Your `db` is `calendar`'s live store" in loops.sent(child)
    assert child.db is source.db and registry.parent_of(child.name) == "planner"
    assert not asker.db.query("SELECT name FROM sqlite_master WHERE name='events'")


def test_historical_fork_uses_live_db_and_keeps_it_on_resume(tmp_path):
    reg = _reborn(tmp_path)
    try:
        source = reg.open("maker")
        source.ws.files.write("version", "old")
        old = source.ws.head
        source.ws.files.write("version", "new")
        source.db.execute("CREATE TABLE events(title TEXT)")
        source.db.execute("INSERT INTO events VALUES ('live')")
        asker = reg.open("boss")
        answer = _delegate(
            reg,
            asker,
            "!text First.",
            name="scout",
            fork_from=f"maker@{old}",
            inherit="fresh",
        )
        child = reg.open(answer.branch)
        assert child.ws.files.read("version") == b"old"
        assert child.db is source.db
        reg.release(child.name)
        reg.delete(source)
        reg.sweep_dbs()
        reg.open("maker").db.execute("CREATE TABLE unrelated(n INT)")
    finally:
        reg.close()
    reg = _reborn(tmp_path)
    try:
        asker = reg.open("boss")
        answer = _delegate(reg, asker, "!text Again.", resume="scout")
        assert answer.status == "answered"
        child = reg.open("boss.scout")
        assert child.db.query("SELECT title FROM events") == [("live",)]
        assert child.db is not reg.open("maker").db and child.db is not asker.db
    finally:
        reg.close()


def test_publication_fork_after_author_deletion(registry):
    source = registry.open("maker")
    source.db.execute("CREATE TABLE events(title TEXT)")
    pub = _make_app(registry, source, "Agenda")
    registry.delete(source)
    asker = registry.open("boss")
    answer = _delegate(registry, asker, "!text Checking.", fork_from=pub["origin"])
    assert answer.status == "answered"
    child = registry.open(answer.branch)
    assert child.db is not asker.db
    assert child.db.query("SELECT title FROM events") == []
    assert pub["origin"] in loops.sent(child)


def test_unowned_tag_does_not_fall_back_to_asker(registry):
    from nontainer import Ref

    source = registry.open("maker")
    registry._store.tags.add(Ref("maker", source.ws.head), "unowned")
    asker = registry.open("boss")
    answer = _delegate(registry, asker, "!text Wrong store.", fork_from="unowned")
    assert answer.status == "failed"
    assert "No live database" in str(answer)
    assert not registry.delegates_of("boss")


def test_a_delegate_and_its_parent_share_one_db(registry):
    """`db` is a handle to an external store, and forking a session is
    not forking the store: the delegate's row names the file its
    parent's row names. So what the delegate's own code writes is
    there for the parent's next turn to read."""
    parent = registry.open("boss")
    parent.db.execute("CREATE TABLE t (n INT)")
    parent.db.execute("INSERT INTO t VALUES (7)")

    answer = _delegate(
        registry,
        parent,
        '!tool run_python {"code": "db.execute(\'INSERT INTO t VALUES (9)\')"}\n'
        "!text Wrote a row.",
    )
    assert answer.status == "answered"
    # the delegate's write, read by the session that asked for it
    assert parent.db.query("SELECT n FROM t ORDER BY n") == [(7,), (9,)]

    child = registry.open(answer.branch)
    assert child.db is parent.db  # one handle, so the writes queue
    assert child.db.query("SELECT n FROM t ORDER BY n") == [(7,), (9,)]
    rows = registry._manifest()["sessions"]
    assert rows[answer.branch]["db"] == rows["boss"]["db"]


def test_releasing_a_delegate_leaves_the_parents_db_open(registry):
    """`release` drops a finished delegate's handles. The db handle is
    not one of them: the file is the parent's, and closing the
    connection the parent is mid-conversation with would be a delegate
    finishing its work by breaking the session that asked."""
    parent = registry.open("boss")
    parent.db.execute("CREATE TABLE t (n INT)")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    assert registry.get(answer.branch) is None  # released when it answered

    parent.db.execute("INSERT INTO t VALUES (1)")
    assert parent.db.query("SELECT n FROM t") == [(1,)]


def test_the_runner_releases_the_delegate_when_it_answers(registry):
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    # handles released, everything on disk kept: the branch is what the
    # parent merges from, and it needs no open session to be there
    assert registry.get(answer.branch) is None
    assert answer.branch in registry.known()


def test_a_delegate_that_never_replies_is_capped(registry, monkeypatch):
    """A turn that produces no prose burns budget; running out resolves
    as `capped` rather than raising — the caller reads a status."""
    turns = []
    monkeypatch.setattr(
        delegates, "_reply", lambda child, since: (turns.append(since), ("", None))[1]
    )
    parent = registry.open("boss")
    runner = delegates.StudioRunner(registry, parent.name, 2)
    with _helper(registry, parent, runner) as helper:
        answer = helper.ask("!text ignored", wait=True)

    assert answer.status == "capped"
    assert len(turns) == 2


def test_a_reply_that_trails_off_on_a_lead_in_is_nudged_to_finish(
    registry, monkeypatch
):
    """The answer is the prose after the last tool call, and a model
    that wrote "Live smoke check (GETs only):" and stopped answered with
    that line alone: the report it meant to write never reached the
    parent. A reply ending on a lead-in is asked to finish."""
    replies = iter(
        [
            ("All 32 green. Live smoke check (GETs only):", None),
            ("Done: 32 tests pass; the smoke check returned 200.", None),
        ]
    )
    prompts = []
    monkeypatch.setattr(delegates, "_reply", lambda child, since: next(replies))
    real_turn = delegates.StudioRunner._turn

    def turn(self, child, prompt):
        prompts.append(prompt)
        return real_turn(self, child, "!text ok")

    monkeypatch.setattr(delegates.StudioRunner, "_turn", turn)
    parent = registry.open("boss")
    runner = delegates.StudioRunner(registry, parent.name, 3)
    with _helper(registry, parent, runner) as helper:
        answer = helper.ask("!text ignored", wait=True)

    assert answer.status == "answered"
    assert answer.text.startswith("Done: 32 tests pass")
    assert len(prompts) == 2
    assert "Live smoke check (GETs only):" in prompts[1]


def test_a_delegate_that_keeps_trailing_off_is_capped_with_what_it_said(
    registry, monkeypatch
):
    """Out of turns, the last lead-in is still more than nothing: it
    comes back with the capped note rather than being dropped."""
    monkeypatch.setattr(
        delegates, "_reply", lambda child, since: ("Checking the endpoint:", None)
    )
    parent = registry.open("boss")
    runner = delegates.StudioRunner(registry, parent.name, 2)
    with _helper(registry, parent, runner) as helper:
        answer = helper.ask("!text ignored", wait=True)

    assert answer.status == "capped"
    assert answer.text.startswith("Checking the endpoint:")
    assert delegates.CAPPED in answer.text


def test_a_lead_in_while_its_own_delegates_work_is_a_wait_not_a_stop(
    registry, monkeypatch
):
    """'Waiting for results:' from a delegate whose own delegates are
    still out is the wait the runner already does, not an unfinished
    reply: it waits for their answers rather than nudging, and spends no
    turns on the lead-in."""
    replies = iter(
        [
            ("Asked two helpers. Waiting for results:", None),
            ("Both helpers answered; here is the summary.", None),
        ]
    )
    prompts = []
    monkeypatch.setattr(delegates, "_reply", lambda child, since: next(replies))

    async def wakes_once(run_turn, sessions, inbox, *, prompt, max_wakes):
        """The wait, as it goes when the delegate's own delegates are
        out after its first reply and then answer."""
        await run_turn(prompt)
        return Settled(await run_turn(None), wakes=1)

    monkeypatch.setattr(delegates, "auntil_settled", wakes_once)
    real_turn = delegates.StudioRunner._turn

    def turn(self, child, prompt):
        prompts.append(prompt)
        return real_turn(self, child, "!text ok")

    monkeypatch.setattr(delegates.StudioRunner, "_turn", turn)
    parent = registry.open("boss")
    runner = delegates.StudioRunner(registry, parent.name, 2)
    with _helper(registry, parent, runner) as helper:
        answer = helper.ask("!text ignored", wait=True)

    assert answer.status == "answered"
    assert answer.text.startswith("Both helpers answered")
    assert len(prompts) == 2 and prompts[1] is None  # woken, not nudged


def test_budget_caps_turns_and_a_nonsense_budget_falls_back(registry):
    runner = delegates.StudioRunner(registry, "boss", 3)
    assert runner._budget(1) == 1
    assert runner._budget(None) == 3
    assert runner._budget("two") == 3  # a model's tool call, not a type error
    assert runner._budget(0) == 3


# -- how delegates appear (and don't) in the studio --------------------------


def test_delegates_stay_out_of_the_rail(registry):
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)

    assert [row["name"] for row in registry.list()] == ["boss"]
    # still a session in every other sense — openable, and known
    assert answer.branch in registry.known()
    assert registry.is_delegate(answer.branch)


def test_a_dotted_name_nobody_forked_is_a_session_like_any_other(registry):
    registry.open("my.notes")
    assert not registry.is_delegate("my.notes")
    assert [row["name"] for row in registry.list()] == ["my.notes"]


def test_a_dotted_session_is_not_owned_by_the_session_it_is_named_under(registry):
    """Ownership is recorded, never inferred. `foo.notes` typed by a
    human is an ordinary session even when `foo` exists beside it."""
    foo = registry.open("foo")
    notes = registry.open("foo.notes")
    _turn(notes, "!text a session of its own")  # gives it a transcript to keep

    assert not registry.is_delegate("foo.notes")
    assert sorted(row["name"] for row in registry.list()) == ["foo", "foo.notes"]

    registry.delete(foo)

    assert [row["name"] for row in registry.list()] == ["foo.notes"]
    assert "foo.notes" in registry._store.sessions()
    assert (registry._store.path / _db_of(registry, "foo.notes")).exists()
    assert (registry._store.path / "events" / "foo.notes.jsonl").exists()


def test_the_delegate_record_outlives_the_registry(registry, tmp_path):
    """The record is in the manifest, so a restart still knows which
    sessions are somebody's delegates."""
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)

    manifest = json.loads((tmp_path / "sessions.json").read_text())
    row = manifest["delegates"][answer.branch]
    assert row["parent"] == "boss"

    reborn = sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=tmp_path,
        default_model="dummy",
    )
    assert reborn.is_delegate(answer.branch)
    assert [row["name"] for row in reborn.list()] == ["boss"]


def test_deleting_a_session_takes_its_delegates_with_it(registry):
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    child = answer.branch
    db = registry._store.path / _db_of(registry, "boss")

    registry.delete(parent)

    assert child not in registry.known()
    assert child not in registry._store.sessions()
    assert not (registry._store.path / "events" / f"{child}.jsonl").exists()
    # the delegate never had a db of its own to take: it named its
    # parent's, and no deletion removes a db file
    assert db.exists()
    # the ownership record goes with the branch it described
    assert registry._manifest()["delegates"] == {}


def test_deleting_a_delegate_on_its_own_takes_its_record(registry):
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)

    registry.delete(registry.open(answer.branch))

    assert registry._manifest()["delegates"] == {}
    assert answer.branch not in registry._store.sessions()
    assert [row["name"] for row in registry.list()] == ["boss"]


# -- the sessions tool, end to end ------------------------------------------


def _turn(session, message, registry=None):
    """One turn, run exactly as the server runs a human's.

    ``registry`` is what the server passes, and what makes the turn
    snapshot its delegates' retention — the tests that care about that
    pass it, the rest run the turn without it."""
    session.turn_lock.acquire()  # _run_turn releases it
    since = session.next_seq
    asyncio.run(turns._run_turn(session, message, registry))
    return [e for e in session.events if e.get("seq", -1) >= since]


def _run_ids(registry, name: str) -> list[str]:
    """The agent's memory on that branch: the runs its conversation
    holds, which is where either loop keeps them."""
    index = conversation.index_of(registry.open(name).ws)
    return list(index.runs) if index is not None else []


def _tool_results(events, name):
    return [
        e["result"] for e in events if e["type"] == "tool_end" and e["name"] == name
    ]


ASK = (
    '!tool sessions {"action": "ask", "name": "scout", "wait": true, '
    '"task": "!tool file_write {\\"path\\": \\"/workspace/scouted.md\\", '
    '\\"content\\": \\"found it\\"}\\n!text Found it."}\n'
    "!text Sent a scout."
)


def test_the_agent_delegates_and_merges_the_work_back(registry):
    parent = registry.open("boss")

    asked = _turn(parent, ASK)
    result = _tool_results(asked, "sessions")[0]
    assert "Found it." in result
    # the tool's own next step, spelled for the terminal
    assert "ws-git merge boss.scout" in result
    # and nothing landed here: a delegate works on a branch of its own
    assert not parent.ws.files.fs.exists("/workspace/scouted.md")

    merged = _turn(
        parent,
        '!tool terminal {"command": "ws-git merge boss.scout"}\n'
        "!text Merged the scout's work.",
    )
    assert _tool_results(merged, "terminal")
    assert parent.ws.files.fs.read("/workspace/scouted.md") == b"found it"


ASK_ASYNC = (
    '!tool sessions {"action": "ask", "name": "scout", '
    '"task": "!tool file_write {\\"path\\": \\"/workspace/scouted.md\\", '
    '\\"content\\": \\"found it\\"}\\n!text Found it."}\n'
    "!text Sent a scout."
)


def _await_delegates(session, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if session.answers():
            return
        time.sleep(0.02)
    stuck.report("no delegate answered in time")
    raise AssertionError("no delegate answered in time")


def _answer_after_turn(parent, message, registry=None):
    # A quick child can ride back on the very tool result that asked it.
    # When a test needs an unread answer, let the parent finish first.
    release = threading.Event()

    async def held_scout(plan):
        if plan.text.startswith("[delegated by"):
            await asyncio.to_thread(release.wait, 30)

    with pytest.MonkeyPatch.context() as patch:
        loops.patch_reply(patch, held_scout)
        try:
            events = _turn(parent, message, registry)
        finally:
            release.set()
        _await_delegates(parent)
    return events


def _await_let_go(session, timeout=20):
    """Wait until the runs behind ``session``'s waiting answers are over.
    A run's note is put a moment before its helper lets go of the run,
    and a sweep in that moment finds the run in flight and spares it."""
    for note in session.answers():
        call = session.call_table.wait(note.call, timeout=timeout)
        assert not call.running, f"{note.call} never let go"


def test_a_delegates_answer_reaches_the_parent_on_its_next_turn(registry):
    parent = registry.open("boss")
    _answer_after_turn(parent, ASK_ASYNC)

    # the rail says an answer is waiting on a session nobody is watching
    assert [r["delegates"] for r in registry.list() if r["name"] == "boss"] == [1]

    events = _turn(parent, "what did the scout say?")
    injected = next(e for e in events if e["type"] == "delegate")
    assert injected["name"] == "boss.scout"
    assert injected["status"] == "answered"
    # mechanism, and the next step spelled for the terminal
    assert "not the person at the keyboard" in injected["text"]
    assert "Found it." in injected["text"]
    assert "ws-git merge boss.scout" in injected["text"]

    # the model was sent it too, ahead of the human's message (the dummy
    # echoes what it was asked when the message carries no directives)
    reply = "".join(e["delta"] for e in events if e["type"] == "text")
    assert reply.startswith("dummy: [delegate `boss.scout` answered")

    # delivered once: the next turn has nothing waiting
    assert [r["delegates"] for r in registry.list() if r["name"] == "boss"] == [0]
    assert not any(e["type"] == "delegate" for e in _turn(parent, "!text ok"))


def test_an_answer_the_tool_waited_for_is_delivered_with_its_result(registry):
    """`wait=True` hands the answer back as the tool's result, so that
    is where the transcript records it: nothing is left to deliver, and
    reading it again with `result` is not a second delivery."""
    parent = registry.open("boss")
    asked = _turn(parent, ASK)
    (delivered,) = [e for e in asked if e["type"] == "delegate"]
    assert delivered["name"] == "boss.scout"
    assert "Found it." in delivered["text"]
    assert parent.answers() == []

    again = _turn(
        parent, '!tool sessions {"action": "result", "name": "scout"}\n!text ok'
    )
    assert "Found it." in _tool_results(again, "sessions")[0]
    assert not any(e["type"] == "delegate" for e in again)


@pytest.mark.parametrize("interface", ["tool", "terminal"])
def test_an_answer_whose_result_the_run_dropped_stays_unread(
    registry, monkeypatch, interface
):
    """The answer is recorded when the run reports the call ended. A
    run cut short before then can drop the result the tool returned, so
    the model never read the answer, and the next turn delivers it."""
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", interface)
    ask = (
        ASK
        if interface == "tool"
        else _terminal("ws-sessions ask --name scout --wait '!text Found it.'")
    )
    parent = registry.open("boss")
    # the end of the call never reaches the turn, as a run cut short
    # between the tool returning and its result landing
    monkeypatch.setattr(parent, "take_returned", lambda result: [])
    asked = _turn(parent, ask)
    assert not any(e["type"] == "delegate" for e in asked)
    assert [note.answer.branch for note in parent.answers()] == ["boss.scout"]

    monkeypatch.undo()
    events = _turn(parent, "!text ok")
    (delivered,) = [e for e in events if e["type"] == "delegate"]
    assert "Found it." in delivered["text"]
    assert parent.answers() == []


def test_a_dropped_reread_of_a_delivered_answer_is_not_delivered_again(
    registry, monkeypatch
):
    """`sessions result` can read again an answer an earlier turn was
    given. When the run drops that call's result, the conversation
    still has the answer from that turn, so the next turn gets nothing."""
    parent = registry.open("boss")
    _answer_after_turn(parent, ASK_ASYNC)
    _turn(parent, "what did the scout say?")  # delivered
    assert parent.answers() == []

    monkeypatch.setattr(parent, "take_returned", lambda result: [])
    reread = _turn(
        parent, '!tool sessions {"action": "result", "name": "scout"}\n!text ok'
    )
    assert "Found it." in _tool_results(reread, "sessions")[0]
    assert parent.answers() == []

    monkeypatch.undo()
    assert not any(e["type"] == "delegate" for e in _turn(parent, "!text ok"))


def _edit(registry, session, seq, message):
    """The /edit route's sequence: rewind, cut the transcript, re-run."""
    session.turn_lock.acquire()  # _run_turn releases it
    registry.rewind_to_event(session, seq)
    since = session.next_seq

    async def go():
        await session.emit({"type": "truncate", "to": seq})
        await turns._run_turn(session, message, registry)

    asyncio.run(go())
    return [e for e in session.events if e.get("seq", -1) >= since]


def test_an_edited_turn_gets_the_delegates_answer_again(registry):
    """Delivery is a fact of the transcript. An edit unsays the turn the
    answer landed in — out of the files, out of the agent's memory, out
    of the visible transcript — so the replacement turn has to carry it
    again or the rewound conversation is missing it for good."""
    parent = registry.open("boss")
    _answer_after_turn(parent, ASK_ASYNC)

    delivered = _turn(parent, "what did the scout say?")
    assert [e["name"] for e in delivered if e["type"] == "delegate"] == ["boss.scout"]

    seq = next(e["seq"] for e in delivered if e["type"] == "user")
    again = _edit(registry, parent, seq, "actually, what did the scout say?")
    assert [e["name"] for e in again if e["type"] == "delegate"] == ["boss.scout"]

    # once, though: the turn after it is not a third delivery
    assert not any(e["type"] == "delegate" for e in _turn(parent, "!text ok"))
    assert [r["delegates"] for r in registry.list() if r["name"] == "boss"] == [0]


def test_an_edit_gives_back_each_answer_it_cut(registry):
    """A delegate resumed before its answer was read answers twice, and
    one turn reads both. Each answer is its own run's: an edit of that
    turn hands both back, not just the delegate's latest."""
    parent = registry.open("boss")
    _answer_after_turn(parent, ASK_ASYNC)
    parent.delegates.ask("!text Found more.", resume="scout")
    deadline = time.monotonic() + 20
    while len(parent.answers()) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert [n.answer.text for n in parent.answers()] == ["Found it.", "Found more."]

    delivered = _turn(parent, "what did the scout say?")
    cut = [e for e in delivered if e["type"] == "delegate"]
    assert [e["name"] for e in cut] == ["boss.scout", "boss.scout"]
    assert cut[0]["started"] != cut[1]["started"]

    seq = next(e["seq"] for e in delivered if e["type"] == "user")
    again = _edit(registry, parent, seq, "actually, what did the scout say?")
    back = [e for e in again if e["type"] == "delegate"]
    assert [e["started"] for e in back] == [e["started"] for e in cut]
    assert "Found it." in back[0]["text"] and "Found more." in back[1]["text"]
    assert not any(e["type"] == "delegate" for e in _turn(parent, "!text ok"))


def test_an_edit_before_the_ask_unsays_the_delegate(registry):
    """Rewinding to a message from before a delegate was asked for puts
    the conversation back to where nobody had asked: its answer is not
    handed to the edited turn, and it is listed nowhere, as the turns
    after the edited message are shown nowhere. Its branch stays."""
    parent = registry.open("boss")
    _turn(parent, "!text before any delegate")
    first = next(e["seq"] for e in parent.events if e["type"] == "user")
    _answer_after_turn(parent, ASK_ASYNC)
    _turn(parent, "what did the scout say?")  # delivered

    again = _edit(registry, parent, first, "!text an edited first message")
    assert not any(e["type"] == "delegate" for e in again)
    assert parent.answers() == []
    assert registry.delegate_rows("boss") == []
    assert [r["delegates"] for r in registry.list() if r["name"] == "boss"] == [0]
    assert not any(e["type"] == "delegate" for e in _turn(parent, "!text ok"))
    # not deleted: the branch is still there, and still says whose it is
    assert registry._store.exists("boss.scout")
    assert registry.delegate_of("boss.scout")["parent"] == "boss"

    # and it stays unsaid across a restart
    reborn = sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=registry._store.path,
        default_model="dummy",
    )
    try:
        assert reborn.delegate_rows("boss") == []
        assert reborn.child_record("boss", "boss.scout").unsaid
    finally:
        reborn.close()


def test_an_edit_cancels_a_delegate_still_at_work(registry):
    """A delegate still running when its ask is unsaid would answer into
    the rewound conversation, and wake it to do so. Its run is stopped
    quietly: nothing reports it, and it is listed nowhere."""
    parent = registry.open("boss")
    _turn(parent, "!text before any delegate")
    first = next(e["seq"] for e in parent.events if e["type"] == "user")
    sleepy = json.dumps({"code": "import time; time.sleep(2)"})
    task = f"!tool run_python {sleepy}\n!text Slept on it."
    _turn(
        parent,
        "!tool sessions "
        + json.dumps({"action": "ask", "name": "scout", "task": task})
        + "\n!text Sent a scout.",
    )
    assert [j.status for j in parent.delegates.list()] == ["running"]

    _edit(registry, parent, first, "!text an edited first message")
    assert parent.delegates.list() == []
    assert [c.quiet for c in parent.call_table.calls() if c.child] == [True]
    time.sleep(3)  # past the end of its run: its answer has landed, or would have
    assert parent.answers() == []
    assert registry.delegate_rows("boss") == []
    assert not any(e["type"] == "delegate" for e in _turn(parent, "!text ok"))


def test_an_edit_unsays_a_delegate_whose_run_has_not_started(registry, monkeypatch):
    """An ask whose run is still queued has a job and no record yet:
    the run writes the record when it starts. The edit unsays it from
    the job, and the record the run writes later says so too."""
    release = threading.Event()
    plain = sessions_mod.Registry.open_delegate

    def queued(self, parent, child):
        release.wait(10)
        return plain(self, parent, child)

    monkeypatch.setattr(sessions_mod.Registry, "open_delegate", queued)
    parent = registry.open("boss")
    _turn(parent, "!text before any delegate")
    first = next(e["seq"] for e in parent.events if e["type"] == "user")
    _turn(parent, ASK_ASYNC)
    assert "boss.scout" not in registry._manifest()["delegates"]  # not yet

    _edit(registry, parent, first, "!text an edited first message")
    release.set()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if all(j.status != "running" for j in parent.delegates.list()):
            break
        time.sleep(0.05)
    time.sleep(0.5)  # its run, if it started, has written its record
    assert all(c.quiet for c in parent.call_table.calls() if c.child == "boss.scout")
    assert parent.answers() == []
    assert registry.delegate_rows("boss") == []
    assert not any(e["type"] == "delegate" for e in _turn(parent, "!text ok"))


def test_pinning_an_unsaid_delegate_answers_with_its_row(registry):
    """Its own view, opened directly, still offers the pin."""
    parent = registry.open("boss")
    _turn(parent, "!text before any delegate")
    first = next(e["seq"] for e in parent.events if e["type"] == "user")
    _answer_after_turn(parent, ASK_ASYNC)
    _edit(registry, parent, first, "!text an edited first message")

    row = registry.pin_delegate("boss", "boss.scout", True)
    assert row["name"] == "boss.scout" and row["pinned"] is True
    assert registry.child_record("boss", "boss.scout").unsaid
    assert registry.delegate_rows("boss") == []


def test_resuming_an_unsaid_delegate_brings_it_back(registry):
    """Asked again, by name, in the conversation that exists now: it is
    part of that conversation, and its answer is delivered."""
    parent = registry.open("boss")
    _turn(parent, "!text before any delegate")
    first = next(e["seq"] for e in parent.events if e["type"] == "user")
    _answer_after_turn(parent, ASK_ASYNC)
    _edit(registry, parent, first, "!text an edited first message")
    assert registry.delegate_rows("boss") == []

    resume = {"action": "ask", "resume": "boss.scout", "task": "!text Looked again."}
    _answer_after_turn(
        parent, "!tool sessions " + json.dumps(resume) + "\n!text Asked again."
    )
    assert [r["name"] for r in registry.delegate_rows("boss")] == ["boss.scout"]
    delivered = _turn(parent, "what did it say this time?")
    assert [e["name"] for e in delivered if e["type"] == "delegate"] == ["boss.scout"]


# -- the published action: apps as a starting point --------------------------

PUBLISHED = '!tool sessions {"action": "published"}\n!text Listed them.'


def _make_app(registry, session, title: str, body: bytes = b"<h1>app</h1>") -> dict:
    """A session with an app under `app/`, a title, and a version."""
    registry.set_agent_title(session.name, title)
    session.ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    session.ws.files.fs.write("/workspace/app/index.html", body)
    session.ws.commit()
    return registry.publish(session.name)


def test_the_published_action_lists_the_apps_the_human_has(registry):
    """What an agent may start from is what the human published, and it
    reads the studio's own app registry — so the list is the rail's."""
    boss = registry.open("boss")
    assert _tool_results(_turn(boss, PUBLISHED), "sessions") == [
        "The human has published nothing yet."
    ]

    first = _make_app(registry, registry.open("alice"), "Revenue dashboard")
    second = _make_app(registry, registry.open("bob"), "Signup funnel")

    listed = _tool_results(_turn(boss, PUBLISHED), "sessions")[0]
    lines = listed.splitlines()
    assert lines[0].endswith("title (current version), origin tag:")
    # newest first, each with the token the terminal and fork_from take
    assert lines[1] == f"- Signup funnel (v1) — {second['origin']}"
    assert lines[2] == f"- Revenue dashboard (v1) — {first['origin']}"
    assert len(lines) == 3


def test_the_published_action_carries_the_description(registry, monkeypatch):
    """A title names an app; the description says what is IN it, which
    is what decides whether starting from this one beats starting from
    a blank page. It rides an indented line under the app it belongs
    to."""
    monkeypatch.setattr(
        summaries_mod,
        "generate_description",
        lambda spec, transcript: "Charts revenue by month over the sales db.",
    )
    boss = registry.open("boss")
    alice = registry.open("alice")
    _turn(alice, "!text Built the dashboard.")
    published = _make_app(registry, alice, "Revenue dashboard")

    lines = _tool_results(_turn(boss, PUBLISHED), "sessions")[0].splitlines()
    assert lines[1] == f"- Revenue dashboard (v1) — {published['origin']}"
    assert lines[2] == "    Charts revenue by month over the sales db."


def test_a_version_with_no_origin_tag_says_so(registry):
    """A row that names no origin has nothing to mount, take from or
    fork — and saying so is better than printing a name that would
    resolve to nothing."""
    published = _make_app(registry, registry.open("alice"), "Revenue dashboard")
    manifest = registry._manifest()
    manifest["apps"][published["token"]]["versions"]["v1"].pop("origin")
    registry._save_manifest(manifest)

    boss = registry.open("boss")
    listed = _tool_results(_turn(boss, PUBLISHED), "sessions")[0]
    assert listed.splitlines()[1] == (
        "- Revenue dashboard (v1) — no origin tag: nothing to start from here"
    )


# -- the others action: which session to ask -----------------------------------

OTHERS = '!tool sessions {"action": "others"}\n!text Listed them.'


def test_the_others_action_lists_the_other_sessions_by_title(registry, monkeypatch):
    """An agent asked to put a question to another session had bare
    branch names to choose from. The rows carry the human's titles,
    most recently active first, and leave out the asker and every
    delegate."""
    monkeypatch.setattr(
        summaries_mod,
        "generate_description",
        lambda spec, transcript: "Charts revenue by month over the sales db.",
    )
    boss = registry.open("boss")
    assert _tool_results(_turn(boss, OTHERS), "sessions") == [
        "There are no other sessions."
    ]

    registry.open("carol")  # opened first, and never named
    alice = registry.open("alice")
    _turn(alice, "!text Built the dashboard.")
    _make_app(registry, alice, "Revenue dashboard")
    bob = registry.open("bob")
    registry.set_agent_title("bob", "County scraper")
    _turn(bob, "!text Scraped it.")
    _delegate(registry, bob, "!text Looked.")  # bob.<pet>: not a row

    lines = _tool_results(_turn(boss, OTHERS), "sessions")[0].splitlines()
    assert lines[0].endswith("fork_from=<name> forks its files and shares its live db:")
    assert lines[1] == "- bob: County scraper (just now, 1 delegate)"
    assert lines[2] == "- alice: Revenue dashboard (just now)"
    assert lines[3] == (
        "    app: Revenue dashboard (v1) — Charts revenue by month over the sales db."
    )
    assert lines[4].startswith("- carol: (untitled) (")
    assert len(lines) == 5


def test_a_session_that_asked_another_says_so(registry):
    """An asker's title is generated from what it asked about, so it can
    read exactly like the session that did the work. Its row names the
    session it asked, and the record survives a reread of the manifest."""
    maker = registry.open("maker")
    _turn(maker, "!text Built the dashboard.")
    asker = registry.open("asker")
    ask = {"action": "ask", "name": "q", "fork_from": "maker", "task": "!text Yes."}
    _answer_after_turn(asker, "!tool sessions " + json.dumps(ask) + "\n!text Asked.")

    assert registry.child_record("asker", "asker.q").origin[0] == "maker"
    rows = {r["name"]: r for r in registry.others("boss")}
    assert rows["asker"]["asked"] == ["maker"]
    assert rows["maker"]["asked"] == []
    boss = registry.open("boss")
    listed = _tool_results(_turn(boss, OTHERS), "sessions")[0]
    assert "- asker: (untitled) (just now, 1 delegate; asked maker)" in listed


def test_an_ask_an_edit_unsaid_is_not_listed(registry):
    """Editing the conversation back to before the ask unsays it, and the
    row stops naming the session it asked."""
    maker = registry.open("maker")
    _turn(maker, "!text Built the dashboard.")
    asker = registry.open("asker")
    _turn(asker, "!text before any ask")
    first = next(e["seq"] for e in asker.events if e["type"] == "user")
    ask = {"action": "ask", "name": "q", "fork_from": "maker", "task": "!text Yes."}
    _answer_after_turn(asker, "!tool sessions " + json.dumps(ask) + "\n!text Asked.")
    assert {r["name"]: r for r in registry.others("boss")}["asker"]["asked"] == [
        "maker"
    ]

    _edit(registry, asker, first, "!text an edited first message")
    assert registry.child_record("asker", "asker.q").unsaid
    assert {r["name"]: r for r in registry.others("boss")}["asker"]["asked"] == []


def test_a_delegate_of_ones_own_names_no_source(registry):
    parent = registry.open("boss")
    _answer_after_turn(parent, ASK_ASYNC)
    assert registry.child_record("boss", "boss.scout").origin is None


def test_a_session_working_now_comes_before_newer_idle_ones(registry, monkeypatch):
    """A turn in progress has not committed, so a busy session's last
    commit is its previous turn. Sorted by that alone it could sit below
    sessions idle since, or fall past the cutoff."""
    for name in ("old", "new"):
        registry.open(name)
    busy = registry._sessions["old"]
    monkeypatch.setattr(type(busy), "busy", property(lambda s: s.name == "old"))
    times = {"old": 100.0, "new": 200.0}
    monkeypatch.setattr(registry, "_last_commit_time", lambda name: times.get(name))
    assert [r["name"] for r in registry.others("boss")] == ["old", "new"]


def test_the_primer_says_a_fork_from_elsewhere_carries_its_conversation():
    """The primer's word on `inherit` must not contradict the default a
    fork from another session gets: "fresh" is the default for a
    delegate of yours only."""
    primer = prompts.DELEGATION_PRIMER
    assert '"fresh", the default for a delegate of yours' in primer
    assert "carries THAT session's conversation" in primer
    assert '"fresh" (the default)' not in primer


def test_others_says_how_long_ago_and_how_many_it_left_out():
    rows = [
        {
            "name": f"s{i}",
            "title": f"Session {i}",
            "busy": i == 0,
            "delegates": 0,
            "active": 1_000_000 - i * 3600 * 30,
            "apps": [],
        }
        for i in range(prompts.OTHERS_SHOWN + 2)
    ]
    lines = prompts._render_others(rows, now=1_000_000).splitlines()
    assert lines[1] == "- s0: Session 0 (working now)"
    assert lines[2] == "- s1: Session 1 (1d ago)"
    assert lines[3] == "- s2: Session 2 (2d ago)"
    assert lines[-1] == "… and 2 more, less recently active"
    assert prompts._ago(59) == "just now"
    assert prompts._ago(3 * 3600) == "3h ago"
    assert prompts._ago(400 * 86400) == "1y ago"


def test_every_other_action_is_nontainers_to_dispatch(registry, monkeypatch):
    """The studio owns the tool and one action; the rest arrive at
    `run_action` as the model sent them, over this session's own
    helper, with waking on: the studio wakes the session when work the
    agent set going reports."""
    import nontainer.sessions

    boss = registry.open("boss")
    seen = {}
    dispatch = nontainer.sessions.run_action

    def spy(helper, action, **kwargs):
        seen["helper"], seen["action"], seen["kwargs"] = helper, action, kwargs
        return dispatch(helper, action, **kwargs)

    monkeypatch.setattr(nontainer.sessions, "run_action", spy)
    result = _tool_results(
        _turn(boss, '!tool sessions {"action": "list"}\n!text ok'), "sessions"
    )[0]

    assert result.startswith("no delegated jobs yet")
    assert seen["action"] == "list"
    assert seen["helper"] is boss.delegates
    assert seen["kwargs"] == {
        "task": "",
        "name": "",
        "paths": None,
        "inherit": "",  # unset: nontainer's default follows fork_from
        "fork_from": "",
        "resume": "",
        "wait": False,
        "wakes": True,
        "stop": None,  # a list waits on nothing a stop could cut short
    }


def test_the_tool_is_nontainers_shape_under_nontainers_name(registry):
    """One `sessions` tool, with nontainer's signature argument for
    argument, so a model that has learned the spelling anywhere can use
    it here. Its description is a constant: a tool description is the
    head of the prompt cache and must not move between turns."""
    import inspect

    boss = registry.open("boss")
    tool = registry._sessions_tool(boss.name, boss.delegates)

    assert tool.__name__ == "sessions"
    assert list(inspect.signature(tool).parameters) == [
        "action",
        "task",
        "name",
        "paths",
        "inherit",
        "fork_from",
        "resume",
        "wait",
    ]
    assert tool.__doc__ is prompts.SESSIONS_TOOL_DESCRIPTION
    assert registry._sessions_tool(boss.name, boss.delegates).__doc__ is tool.__doc__
    assert '  action="published"' in tool.__doc__
    assert '  action="others"' in tool.__doc__

    # and the agent is handed it once: nontainer's is not registered
    # beside it. The toolkit still KNOWS the helper — that is what lets
    # it hand a delegate's answer over mid-turn — but it learned it
    # after construction, which is the half that registers no tool.
    if boss.loop == "agno":
        toolkit = boss.driver.agent.tools[0]
        assert toolkit.sessions is boss.delegates
        assert [f for f in toolkit.functions if f == "sessions"] == []
    assert loops.tool_names(boss).count("sessions") == 1


NOTE = "the CSV comes in UTF-16, which is why the loader decodes"


def test_an_agent_starts_from_an_app_whose_session_is_gone(registry, tmp_path):
    """The workflow the origin tag exists for. A session builds an app
    and publishes it; the session is deleted; a later session mounts
    that origin, takes a file out of it, and puts a question to the
    agent that built it — none of which the published version alone
    could answer, since it holds `app/` and nothing else."""
    maker = registry.open("maker")
    registry.set_agent_title("maker", "Revenue dashboard")
    _turn(
        maker,
        '!tool file_write {"path": "/workspace/app/index.html", '
        '"content": "<h1>revenue</h1>"}\n'
        '!tool file_write {"path": "/workspace/notes/loader.md", '
        f'"content": "{NOTE}"}}\n'
        "!text Built the dashboard.",
    )
    published = registry.publish("maker")
    tag = published["origin"]
    remembered = _run_ids(registry, "maker")
    assert remembered

    registry.delete(maker)
    assert "maker" not in registry._store.sessions()

    builder = registry.open("builder")
    assert tag in _tool_results(_turn(builder, PUBLISHED), "sessions")[0]

    # MOUNTED: the origin is the whole tree, where the version is `app/`
    mounted = _turn(
        builder,
        f'!tool terminal {{"command": "ws-git worktree add old {tag}"}}\n'
        "!text Mounted it.",
    )
    # The verb's own answer first, and the exact line a mount prints,
    # so a mount that did not happen is reported as what the terminal
    # said and not as a missing file. A refusal from the verb also
    # contains the word "worktree", so the word alone proves nothing.
    said = _tool_results(mounted, "terminal")[0]
    assert said.startswith("worktree old: ") and said.rstrip().endswith(
        "(read-only)"
    ), said
    fs = builder.ws.files.fs
    # What the mount holds, before what one file in it says: a file
    # that is not there is then reported beside the tree it is missing
    # from, and beside what the terminal claimed to have mounted.
    mounted_tree = sorted(fs.list("/workspace/old", recursive=True))
    assert "app/index.html" in mounted_tree, (said, mounted_tree)
    assert "notes/loader.md" in mounted_tree, (said, mounted_tree)
    assert fs.read("/workspace/old/app/index.html") == b"<h1>revenue</h1>"
    assert fs.read("/workspace/old/notes/loader.md").decode() == NOTE

    # TAKEN FROM: one path, landed here
    _turn(
        builder,
        f'!tool terminal {{"command": "ws-git checkout {tag} -- notes/loader.md"}}\n'
        "!text Took the note.",
    )
    assert fs.read("/workspace/notes/loader.md").decode() == NOTE

    # ASKED: a clone of the agent that built it, memory included
    answer = _delegate(
        registry,
        builder,
        "!text The loader decodes UTF-16.",
        fork_from=tag,
        inherit="full",
    )
    assert answer.status == "answered"
    # The chat db reads the clone as its own session: the maker's runs
    # first, then the turn the question just produced, which the db
    # accepted as the child's — memory read and memory written.
    recalled = _run_ids(registry, answer.branch)
    assert recalled[: len(remembered)] == remembered
    assert len(recalled) == len(remembered) + 1
    # and the files came with it, which a fresh inherit would give too
    child = registry.open(answer.branch)
    assert child.ws.files.fs.read("/workspace/notes/loader.md").decode() == NOTE


async def _dies_partway():
    """A sentence, then the provider dies mid-run."""
    yield "Got part of the way. "
    raise RuntimeError("provider exploded")


def test_a_failure_after_partial_prose_is_failed_not_answered(tmp_path):
    """Prose that simply stops reads as a complete answer. A run that
    died says so, and keeps what the delegate managed to say."""
    registry = sessions_mod.Registry(
        **loops.replying(_dies_partway),
        store=tmp_path,
        default_model="dummy",
    )
    try:
        parent = registry.open("boss")
        answer = _delegate(registry, parent, "look into it")
    finally:
        registry.close()

    assert answer.status == "failed"
    assert "Got part of the way." in answer.text
    assert "provider exploded" in answer.text


# -- a swept branch: the `expired` status ------------------------------------


def test_a_swept_delegate_is_not_deliverable(registry):
    """Retention for a delegate's branch is an idle TTL, and a sweep
    takes the branch of a job nobody read, with its waiting note. What is
    left is a record marked expired, with no answer behind it: `result`
    on one raises rather than answering, so an expired job is not
    something the next turn can deliver and not something the rail
    should count."""
    parent = registry.open("boss")
    _answer_after_turn(parent, ASK_ASYNC)
    _await_let_go(parent)
    assert [r["delegates"] for r in registry.list() if r["name"] == "boss"] == [1]

    assert parent.call_table.sweep(idle=0, min_age=0) == ["boss.scout"]

    assert parent.answers() == []
    # the badge counts what a turn would deliver, so it clears with it
    assert [r["delegates"] for r in registry.list() if r["name"] == "boss"] == [0]
    assert not any(e["type"] == "delegate" for e in _turn(parent, "!text ok"))


# -- the ws-git gate: one answer, from the function that wired it ------------


def test_a_session_records_whether_ws_git_installed(registry):
    """`register_wsgit` says whether the agent can type the verb, and
    the session keeps that answer. Everything that teaches the verb —
    the primer, a delegate's brief — asks the session rather than
    re-reading the runtime flags the function read itself."""
    session = registry.open("boss")
    assert session.wsgit is True
    assert prompts._versioning_primer(True) is prompts.VERSIONING_PRIMER
    assert prompts._versioning_primer(False) == ""


def test_no_verb_no_delegation_half(registry, monkeypatch):
    """An executor that can carry neither an injected command nor a
    ferried ws-* verb installs nothing, and the agent is told so: it is
    taught to ask a delegate for findings instead of for edits, and
    never taught a spelling that answers `command not found`."""
    monkeypatch.setattr(sessions_mod, "register_wsgit", lambda ws: False)
    session = registry.open("verbless")

    assert session.wsgit is False
    primer = prompts._delegation_primer(True, False)
    assert primer is prompts.NO_VERSIONING_PRIMER
    assert "ws-git" not in primer
    assert "ws-git" not in loops.instructions(session)
    # and a delegate of that session opens with the same honesty
    assert delegates.VERSIONING not in delegates.brief("boss", None, versioning=False)
    assert delegates.VERSIONING in delegates.brief("boss", None, versioning=True)


def test_a_delegates_brief_follows_the_sessions_own_answer(registry, monkeypatch):
    """The brief is built from what the child session recorded, not
    from a second reading of the executor's flags."""
    monkeypatch.setattr(sessions_mod, "register_wsgit", lambda ws: False)
    parent = registry.open("boss")
    runner = delegates.StudioRunner(registry, "boss", 1)

    assert delegates.VERSIONING not in runner._brief(parent, None)

    parent.wsgit = True
    assert delegates.VERSIONING in runner._brief(parent, None)


def test_a_delegate_can_start_from_another_sessions_commit(registry):
    """What the primer promises about `fork_from`, end to end: every
    session in this studio is in one store, so a commit of one is a
    fork point for a delegate of another — it opens holding that
    session's tree, and its answer still comes back to the session that
    asked."""
    other = registry.open("other")
    other.ws.files.write("/workspace/from_other.md", "written elsewhere")
    other.ws.commit(info={"tool": "test"})
    parent = registry.open("boss")

    answer = _delegate(
        registry,
        parent,
        '!tool terminal {"command": "cat /workspace/from_other.md"}\n'
        "!text Read the other session's file.",
        fork_from=f"other@{other.ws.head}",
    )

    assert answer.status == "answered"
    child = registry.open(answer.branch)
    assert child.ws.files.fs.read("/workspace/from_other.md") == b"written elsewhere"
    # and it started there, not here: the asking session never had it
    assert not parent.ws.files.fs.exists("/workspace/from_other.md")


def test_a_delegates_own_turn_is_run_with_the_registry(registry, monkeypatch):
    """The runner drives a delegate's turn the way the server drives a
    human's, and that includes handing over the registry: a delegate
    may delegate, and what its job table knows is written down on the
    turn that ends — the runner releases the child, and the table, as
    soon as it answers."""
    seen = []
    original = turns._run_turn

    async def spy(session, message, reg=None):
        seen.append(reg)
        await original(session, message, reg)

    monkeypatch.setattr(turns, "_run_turn", spy)
    parent = registry.open("boss")

    _delegate(registry, parent, WRITE_A_NOTE)

    assert seen and all(reg is registry for reg in seen)


def test_a_delegate_that_pinned_its_own_delegate_is_believed_after_it_goes(
    registry,
):
    """The nested case, end to end: a delegate of a delegate is in the
    CHILD's call table, which is stored, so the pin outlives the child's
    session, and the sweep reads it there and spares the subtree."""
    registry.open("boss")
    child = registry.open_delegate("boss", "boss.scout")
    child.delegates.ask("!text Had a look.", name="finch", wait=True)
    grandchild = "boss.scout.finch"
    assert _record(registry, grandchild)["parent"] == "boss.scout"
    child.delegates.pin(grandchild)

    _turn(child, "!text done", registry)
    registry.release(child.name)

    assert registry.child_record("boss.scout", grandchild).pinned is True
    _idle_now(registry)
    assert registry.sweep() == []
    assert grandchild in registry._store.sessions()


# -- retention: the studio schedules what nontainer supplies -----------------


def _record(registry, child=None):
    """The delegates record, or one child's row in it."""
    record = registry._manifest()["delegates"]
    return record if child is None else record[child]


def _tiny_ttl(tmp_path, hours=1e-9):
    """A registry whose delegates are idle the moment they answer."""
    return sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=tmp_path,
        default_model="dummy",
        delegate_ttl=hours,
    )


def _idle_now(registry):
    """Shrink ``registry``'s TTL so its delegates are idle the moment
    they answer: the sweep reads the clock, and a test cannot wait a day."""
    registry.delegate_ttl_hours = 1e-9


def _asked_tree(registry):
    """``boss`` asked ``boss.scout``, which asked ``boss.scout.finch``:
    both answered, and neither is open."""
    parent = registry.open("boss")
    _delegate(registry, parent, "!text Had a look.", name="scout")
    scout = registry.open("boss.scout")
    scout.delegates.ask("!text Looked closer.", name="finch", wait=True)
    registry.release("boss.scout")
    return parent


def test_the_setting_is_hours_and_a_bad_one_falls_back(monkeypatch):
    """The TTL is read where the other settings are read, in the unit
    the decision is made in. A value that is not a number keeps the
    default rather than taking the studio down at startup."""
    assert config._delegate_ttl_hours() == 24.0
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_TTL", "2")
    assert config._delegate_ttl_hours() == 2.0
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_TTL", "overnight")
    assert config._delegate_ttl_hours() == 24.0
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_TTL", "-3")
    assert config._delegate_ttl_hours() == 0.0


def test_the_call_table_carries_what_the_sweep_measures(registry):
    """A delegate has been dealt with as of the moment it was asked for,
    and its parent's call table says so; the manifest says only whose it
    is."""
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)

    assert _record(registry, answer.branch) == {"parent": "boss"}
    child = registry.child_record("boss", answer.branch)
    assert child.touched > time.time() - 60
    assert child.pinned is False


def test_an_older_record_reads_as_its_parent(registry, tmp_path):
    """The record was `{child: parent}`, then a row that also carried
    retention, which the call table keeps now. Either reads as whose
    the delegate is."""
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    path = tmp_path / "sessions.json"
    manifest = json.loads(path.read_text())
    for old in ("boss", {"parent": "boss", "touched": 1.0, "kept": True}):
        manifest["delegates"] = {answer.branch: old}
        path.write_text(json.dumps(manifest))
        assert _record(registry, answer.branch) == {"parent": "boss"}


def test_a_delegate_nobody_read_is_swept_after_the_ttl(tmp_path):
    """A delegate's branch is swept by nontainer's own rule, with its
    waiting note, and the studio takes the record, the session row and
    the transcript with the branch."""
    registry = _tiny_ttl(tmp_path)
    try:
        parent = registry.open("boss")
        _answer_after_turn(parent, ASK_ASYNC, registry)
        _await_let_go(parent)
        child = "boss.scout"
        assert (tmp_path / "events" / f"{child}.jsonl").exists()

        assert registry.sweep() == [child]

        assert child not in registry._store.sessions()
        assert child not in registry.known()
        assert _record(registry) == {}
        assert not (tmp_path / "events" / f"{child}.jsonl").exists()
        # and the badge clears with it: a swept job has no answer left
        assert [r["delegates"] for r in registry.list() if r["name"] == "boss"] == [0]
    finally:
        registry.close()


def test_a_delegate_from_before_a_restart_is_swept_too(registry, tmp_path):
    """The parent's call table is stored, so a delegate asked for before
    the last restart is swept from it like any other, its parent open
    or not."""
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    registry.close()

    reborn = _reborn(tmp_path)
    try:
        assert reborn.sweep() == []  # not idle yet
        assert "boss" not in reborn._sessions

        _idle_now(reborn)
        assert reborn.sweep() == [answer.branch]
        assert answer.branch not in reborn._store.sessions()
        assert _record(reborn) == {}
    finally:
        reborn.close()


def test_the_sweep_runs_when_the_registry_opens(registry, tmp_path):
    """Retention is a verb somebody schedules, and opening the store is
    the first of the two moments the studio schedules it for."""
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    registry.close()

    reborn = _tiny_ttl(tmp_path)
    try:
        assert answer.branch not in reborn._store.sessions()
        assert _record(reborn) == {}
    finally:
        reborn.close()


def test_no_ttl_no_sweep(registry, tmp_path):
    """`0` is retention off: nothing ages out, however long ago it was
    asked for."""
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    registry.close()

    reborn = _tiny_ttl(tmp_path, hours=0)
    try:
        assert reborn.sweep() == []
        assert answer.branch in reborn._store.sessions()
    finally:
        reborn.close()


def test_a_pinned_delegate_is_not_swept(registry):
    """A pin exempts a delegate for good. It is the child's record in
    the parent's call table, which the sweep reads."""
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    row = registry.pin_delegate("boss", answer.branch, True)

    assert row["pinned"] is True
    assert registry.child_record("boss", answer.branch).pinned is True
    _idle_now(registry)
    assert registry.sweep() == []
    assert answer.branch in registry._store.sessions()


def test_a_pin_the_agent_asked_for_survives_a_restart(tmp_path):
    """`sessions pin` pins the child in its parent's call table, which
    is stored: the delegate an agent pinned last night is not swept this
    morning."""
    registry = _tiny_ttl(tmp_path, hours=24)
    try:
        parent = registry.open("boss")
        _answer_after_turn(parent, ASK_ASYNC, registry)
        parent.delegates.pin("boss.scout")  # what the tool's pin calls
    finally:
        registry.close()

    reborn = _tiny_ttl(tmp_path)  # sweeps at open
    try:
        assert "boss.scout" in reborn._store.sessions()
        assert reborn.sweep() == []
        assert reborn.delegate_rows("boss")[0]["pinned"] is True
    finally:
        reborn.close()


def test_reading_an_answer_does_not_move_the_delegates_clock(tmp_path):
    """Retention is an idle TTL counted from the delegate's last ask, pin
    or run end, as its parent's call table records them: reading the
    answer is a read and changes none of it, and the expiry the rail
    shows stands. A delegate worth keeping past it is pinned."""
    registry = _tiny_ttl(tmp_path, hours=24)
    try:
        parent = registry.open("boss")
        _answer_after_turn(parent, ASK_ASYNC, registry)
        (row,) = registry.delegate_rows("boss")
        time.sleep(0.01)

        _turn(parent, "what did the scout say?", registry)

        (read,) = registry.delegate_rows("boss")
        assert read["delivered"] is True
        assert (read["touched"], read["expires"]) == (row["touched"], row["expires"])
    finally:
        registry.close()


def test_a_row_says_when_the_sweep_may_take_it(tmp_path):
    """What the delegate's view shows beside the pin, so the button says
    what it is for: an idle delegate expires a TTL after it was last
    dealt with, and a pinned one does not."""
    registry = _tiny_ttl(tmp_path, hours=24)
    try:
        parent = registry.open("boss")
        _answer_after_turn(parent, ASK_ASYNC, registry)
        row = registry.delegate_rows("boss")[0]
        assert row["expires"] == pytest.approx(row["touched"] + 24 * 3600)

        registry.pin_delegate("boss", "boss.scout", True)
        assert registry.delegate_rows("boss")[0]["expires"] is None
        registry.pin_delegate("boss", "boss.scout", False)
        assert registry.delegate_rows("boss")[0]["expires"] is not None
    finally:
        registry.close()

    off = _tiny_ttl(tmp_path, hours=0)  # no sweep, so nothing expires
    try:
        assert off.delegate_rows("boss")[0]["expires"] is None
    finally:
        off.close()


def test_unpinning_takes_the_pin_back(tmp_path):
    """The human's un-pin takes the pin back in the parent's call table:
    the agent's job list, the rail and the sweep all read it there, and
    a restart keeps it."""
    registry = _tiny_ttl(tmp_path, hours=24)
    try:
        parent = registry.open("boss")
        _answer_after_turn(parent, ASK_ASYNC, registry)
        registry.pin_delegate("boss", "boss.scout", True)
        assert parent.delegates.list()[0].pinned is True

        row = registry.pin_delegate("boss", "boss.scout", False)

        assert row["pinned"] is False
        assert parent.delegates.list()[0].pinned is False
        assert registry.delegate_rows("boss")[0]["pinned"] is False
    finally:
        registry.close()

    reborn = _tiny_ttl(tmp_path)  # sweeps at open
    try:
        assert "boss.scout" not in reborn._store.sessions()
        assert _record(reborn) == {}
    finally:
        reborn.close()


def test_pinning_a_closed_sessions_delegate_pins_its_job(tmp_path):
    """The pin is the parent's call table's even while the session that
    asked is closed, so the session finds the delegate pinned when it
    opens."""
    _asked_before_a_restart(tmp_path)

    registry = _tiny_ttl(tmp_path, hours=24)
    try:
        registry.pin_delegate("boss", "boss.scout", True)
        assert "boss" not in registry._sessions
        parent = registry.open("boss")
        assert parent.delegates.list()[0].pinned is True
    finally:
        registry.close()


def test_a_pinned_grandchild_holds_its_whole_subtree(registry):
    """A delegate may delegate, and a swept parent's subtree goes with
    it. A pin stops that: the branch under it is the one somebody meant
    to come back to, and it is only reachable through the record the
    parent's deletion would take. Sparing the root is not a pin of it."""
    _asked_tree(registry)
    registry.pin_delegate("boss.scout", "boss.scout.finch", True)
    _idle_now(registry)

    assert registry.sweep() == []
    assert "boss.scout" in registry._store.sessions()
    assert "boss.scout.finch" in registry._store.sessions()
    assert registry.delegate_rows("boss")[0]["pinned"] is False

    # let the grandchild go and the subtree goes together
    registry.pin_delegate("boss.scout", "boss.scout.finch", False)
    assert registry.sweep() == ["boss.scout", "boss.scout.finch"]
    assert _record(registry) == {}


def test_the_sweep_leaves_a_delegate_the_registry_holds_open(registry):
    """Deleting the branch under a live workspace would leave it unable
    to commit, so an open delegate is spared."""
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    registry.open(answer.branch)
    _idle_now(registry)

    assert registry.sweep() == []
    assert answer.branch in registry._store.sessions()

    registry.release(answer.branch)
    assert registry.sweep() == [answer.branch]


def test_an_open_grandchild_holds_the_subtree_it_is_in(registry):
    """A delegate's own delegates go with it, so one of them being open
    is the parent's problem too: deleting the subtree would pull an open
    workspace's branch out from under it, so the whole subtree stays."""
    _asked_tree(registry)
    registry.open("boss.scout.finch")
    _idle_now(registry)

    assert registry.sweep() == []
    assert "boss.scout" in registry._store.sessions()

    registry.release("boss.scout.finch")
    assert registry.sweep() == ["boss.scout", "boss.scout.finch"]


def test_the_rows_say_what_became_of_each_delegate(tmp_path):
    """The per-session listing: each delegate as its parent's call table
    records it, which a restart keeps."""
    registry = _tiny_ttl(tmp_path, hours=24)
    try:
        parent = registry.open("boss")
        _answer_after_turn(parent, ASK_ASYNC, registry)

        (row,) = registry.delegate_rows("boss")
        assert row["name"] == "boss.scout"
        assert row["status"] == "answered"
        assert row["known"] is True
        assert row["pinned"] is False
    finally:
        registry.close()

    reborn = _tiny_ttl(tmp_path, hours=24)
    try:
        (row,) = reborn.delegate_rows("boss")
        assert row["known"] is True
        assert row["status"] == "answered"
    finally:
        reborn.close()


def test_a_delegate_of_another_session_is_not_this_ones_to_pin(registry):
    parent = registry.open("boss")
    answer = _delegate(registry, parent, WRITE_A_NOTE)
    registry.open("other")

    assert registry.delegate_rows("other") == []
    with pytest.raises(KeyError):
        registry.pin_delegate("other", answer.branch, True)


def test_the_primer_says_the_number_and_the_verb(registry, tmp_path):
    """nontainer's `sessions` tool says `pin` exists. Whether anything
    sweeps, and on what clock, is the studio's to say — so the agent is
    told the hours and that it is on."""
    primer = prompts._retention_primer(24)
    assert "24 hours" in primer
    assert "sessions pin" in primer
    assert prompts._retention_primer(0) == ""
    assert primer in loops.instructions(registry.open("boss"))

    off = sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=tmp_path / "off",
        default_model="dummy",
        delegate_ttl=0,
    )
    try:
        assert "is swept" not in loops.instructions(off.open("boss"))
    finally:
        off.close()


def test_the_primer_says_what_a_delegate_starts_from(registry):
    """A delegate forked before the files it builds against exist cannot
    see them, and an agent that thought only commits travel wrote a
    contract into the task for want of knowing that. The primer says
    what a delegate starts from, that it shares the db, and which
    `inherit` to choose."""
    instructions = loops.instructions(registry.open("boss"))
    assert "starts from your tree as it is the moment you ask" in instructions
    assert "It shares your `db`" in instructions
    assert '"full" is this conversation up to your last finished turn' in instructions


# -- the nesting cap: a delegate is a full agent ----------------------------


def _tool(session):
    """The `sessions` tool as the agent holds it."""
    return loops.tool(session, "sessions")


def _nest(registry, *names):
    """A chain of delegates, each forked by the one before it."""
    session = registry.open(names[0])
    for parent, child in zip(names, names[1:]):
        session = registry.open_delegate(parent, child)
    return session


def test_the_depth_setting_is_hops_and_a_bad_one_falls_back(monkeypatch, tmp_path):
    """Read where the other settings are read, in the unit the rule is
    stated in. A value that is not a number keeps the default rather
    than taking the studio down at startup."""
    assert config._delegate_depth() == 2
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_DEPTH", "deep")
    assert config._delegate_depth() == 2
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_DEPTH", "-1")
    assert config._delegate_depth() == 0

    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_DEPTH", "1")
    registry = sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=tmp_path,
        default_model="dummy",
    )
    try:
        # one hop: the session a human started delegates, and its
        # delegate does the work itself
        child = _nest(registry, "boss", "boss.scout")
        assert registry.delegate_depth == 1
        assert registry.at_depth_cap("boss") is False
        assert "refused" in _tool(child)(action="ask", task="have a look")
    finally:
        registry.close()


def test_depth_is_counted_off_the_record_and_not_off_the_name(registry):
    """A dot is a naming convention and a human may type one, so the
    hops are walked over who forked whom."""
    _nest(registry, "boss", "boss.scout", "boss.scout.finch")
    registry.open("boss.notes")  # a human's own session, named under boss

    assert registry.depth_of("boss") == 0
    assert registry.depth_of("boss.scout") == 1
    assert registry.depth_of("boss.scout.finch") == 2
    assert registry.depth_of("boss.notes") == 0
    assert registry.depth_of("nobody") == 0


def test_a_grandchild_is_refused_a_delegate_and_told_what_to_do(registry):
    """Two hops is as deep as forks nest by default: the session a
    human started delegates, its delegate delegates, and the one after
    that does the work itself."""
    grandchild = _nest(registry, "boss", "boss.scout", "boss.scout.finch")

    refused = _tool(grandchild)(action="ask", task="have a look at this")

    assert "refused" in refused
    # the way forward, not just the wall
    assert "Do the task yourself" in refused
    assert "answer with what you have found" in refused
    # and nothing was forked to say it
    assert registry.delegates_of("boss.scout.finch") == []
    # the rest of the tool is untouched
    assert "no delegated jobs yet" in _tool(grandchild)(action="list")


def test_the_asks_above_the_cap_go_through(registry):
    """A missing task is nontainer's refusal, not the studio's: reading
    it back is how a test knows the ask reached the dispatch rather
    than stopping at the gate."""
    _nest(registry, "boss", "boss.scout")

    for name in ("boss", "boss.scout"):
        assert registry.at_depth_cap(name) is False
        assert "needs a task" in _tool(registry.open(name))(action="ask")


def test_zero_is_no_cap_at_all(tmp_path):
    """`0` turns the cap off: delegation nests as far as the agents
    take it."""
    registry = sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=tmp_path,
        default_model="dummy",
        delegate_depth=0,
    )
    try:
        deep = _nest(registry, "boss", "boss.a", "boss.a.b", "boss.a.b.c")
        assert registry.depth_of(deep.name) == 3
        assert registry.at_depth_cap(deep.name) is False
        assert "needs a task" in _tool(deep)(action="ask")
    finally:
        registry.close()


def test_only_the_session_at_the_cap_is_told_about_it(registry):
    """A cap nobody above it will hit is a sentence every session pays
    for in prompt, so it is told to the one it binds."""
    grandchild = _nest(registry, "boss", "boss.scout", "boss.scout.finch")

    assert prompts.DEPTH_CAP_PRIMER in loops.instructions(grandchild)
    for name in ("boss", "boss.scout"):
        assert prompts.DEPTH_CAP_PRIMER not in (loops.instructions(registry.open(name)))


# -- the tool-call cap: a delegate's loop has nobody watching it ------------


def test_the_tool_call_setting_is_calls_and_a_bad_one_falls_back(monkeypatch):
    """Read where the other settings are read. A value that is not a
    number keeps the default rather than taking the studio down at
    startup."""
    assert config._delegate_tool_calls() == 60
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_TOOL_CALLS", "12")
    assert config._delegate_tool_calls() == 12
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_TOOL_CALLS", "lots")
    assert config._delegate_tool_calls() == 60
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_TOOL_CALLS", "-1")
    assert config._delegate_tool_calls() == 0


def test_only_a_delegates_agent_carries_the_cap(registry):
    """The human's session is watched and can be stopped; a delegate's
    turn is neither, which is the whole of why one has the cap and the
    other does not."""
    parent = registry.open("boss")
    child = registry.open_delegate("boss", "boss.scout")

    assert loops.tool_call_cap(parent) is None
    assert loops.tool_call_cap(child) == registry.delegate_tool_calls == 60


def test_no_cap_no_limit(tmp_path):
    """`0` is the cap off: a delegate's loop is bounded by its turns
    and nothing else."""
    registry = sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=tmp_path,
        default_model="dummy",
        delegate_tool_calls=0,
    )
    try:
        registry.open("boss")
        child = registry.open_delegate("boss", "boss.scout")
        assert loops.tool_call_cap(child) is None
    finally:
        registry.close()


def test_a_delegate_asked_after_the_sweep_answers_without_a_turn(registry):
    """`sessions ask` puts a run on the loop, and one that starts once
    shutdown has swept the jobs in flight is one the sweep never saw.
    It answers at once rather than start a turn the close would then
    wait out."""
    parent = registry.open("boss")
    assert registry.stop_delegate_runs() == []

    answer = parent.delegates.ask("!text Found it.", name="scout", wait=True)

    assert answer.status == "failed"
    assert delegates.SHUT_DOWN in answer.text
    assert not (registry._store.path / "events" / "boss.scout.jsonl").exists()


def test_a_delegate_past_the_cap_stops_calling_and_still_answers(tmp_path):
    """What the cap buys, end to end: the calls past it do not run, and
    the turn still resolves into an answer rather than hanging."""
    registry = sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=tmp_path,
        default_model="dummy",
        delegate_tool_calls=2,
    )
    try:
        parent = registry.open("boss")
        answer = _delegate(
            registry,
            parent,
            "\n".join(
                '!tool file_write {"path": "/workspace/n%d.md", "content": "%d"}'
                % (i, i)
                for i in range(3)
            )
            + "\n!text Wrote what I could.",
        )

        assert answer.status == "answered"
        assert answer.text == "Wrote what I could."
        child = registry.open(answer.branch)
        assert child.ws.files.fs.exists("/workspace/n0.md")
        assert child.ws.files.fs.exists("/workspace/n1.md")
        assert not child.ws.files.fs.exists("/workspace/n2.md")
    finally:
        registry.close()


# -- delegates across a restart ----------------------------------------------


def _reborn(tmp_path):
    """A registry over a store some earlier process was using."""
    return sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=tmp_path,
        default_model="dummy",
    )


def _asked_before_a_restart(tmp_path):
    """A parent whose delegate answered under a registry since closed."""
    registry = _reborn(tmp_path)
    try:
        parent = registry.open("boss")
        _answer_after_turn(parent, ASK_ASYNC, registry)
    finally:
        registry.close()


def _sessions_call(**call) -> str:
    """A scripted turn that makes one `sessions` call, then says ok."""
    return f"!tool sessions {json.dumps(call)}\n!text ok"


def test_a_delegate_from_before_a_restart_can_be_resumed(tmp_path):
    """Its job is in the parent's stored ledger, so a restart leaves a
    delegate where it was: answered, and ready for its next task,
    whichever way the resume is spelled."""
    _asked_before_a_restart(tmp_path)

    registry = _reborn(tmp_path)
    try:
        parent = registry.open("boss")
        assert [job.name for job in parent.delegates.list()] == ["boss.scout"]
        for call in (
            {"action": "resume", "name": "scout", "task": "!text more"},
            {"action": "ask", "resume": "boss.scout", "task": "!text again"},
        ):
            events = _answer_after_turn(parent, _sessions_call(**call), registry)
            (said,) = _tool_results(events, "sessions")
            assert said.startswith("sent to boss.scout")
    finally:
        registry.close()


def test_a_delegate_resumes_its_own_delegate_after_answering(registry):
    """A delegate's session is closed when it answers, and its helper
    with it, with no restart at all. Its jobs are in its stored ledger,
    so asked again, it can resume a delegate of its own."""
    parent = registry.open("boss")
    nested = _sessions_call(
        action="ask", name="leaf", task="!text leaf done", wait=True
    )
    _turn(parent, _sessions_call(action="ask", name="mid", task=nested, wait=True))
    assert "boss.mid.leaf" in registry._manifest()["delegates"]

    again = _sessions_call(action="resume", name="leaf", task="!text more", wait=True)
    _turn(parent, _sessions_call(action="resume", name="mid", task=again, wait=True))
    mid = registry.open("boss.mid")
    said = _tool_results(mid.snapshot(), "sessions")[-1]
    assert not said.startswith("sessions resume:")
    assert "more" in said


def test_a_resume_at_the_depth_cap_is_not_refused_as_a_fork(tmp_path):
    """An `ask` that resumes forks nothing, so the depth cap isn't its
    answer: the delegate already there takes its next task."""
    before = _reborn(tmp_path)
    try:
        nested = _sessions_call(
            action="ask", name="leaf", task="!text leaf done", wait=True
        )
        _turn(
            before.open("boss"),
            _sessions_call(action="ask", name="mid", task=nested, wait=True),
            before,
        )
    finally:
        before.close()

    # the cap lowered since: the delegate now sits at it
    registry = sessions_mod.Registry(
        model_factory=lambda *a, **k: DummyModel(),
        store=tmp_path,
        default_model="dummy",
        delegate_depth=1,
    )
    try:
        assert registry.at_depth_cap("boss.mid")
        events = _turn(
            registry.open("boss.mid"),
            _sessions_call(action="ask", resume="leaf", task="!text more"),
            registry,
        )
        (said,) = _tool_results(events, "sessions")
        assert said.startswith("sent to boss.mid.leaf")
    finally:
        registry.close()


def test_a_delegates_answer_from_before_a_restart_arrives_on_the_next_turn(
    tmp_path,
):
    """The answer is in the parent's stored ledger, so a restart loses
    none of it: the next turn delivers it as if the studio had never
    stopped, and only once."""
    _asked_before_a_restart(tmp_path)

    registry = _reborn(tmp_path)
    try:
        parent = registry.open("boss")
        events = _turn(parent, "where are we?", registry)
        (note,) = [e for e in events if e["type"] == "delegate"]
        assert note["name"] == "boss.scout"
        assert note["status"] == "answered"
        assert "Found it." in note["text"]
        assert not any(
            e["type"] == "delegate" for e in _turn(parent, "!text ok", registry)
        )
    finally:
        registry.close()

    again = _reborn(tmp_path)
    try:
        assert not any(
            e["type"] == "delegate"
            for e in _turn(again.open("boss"), "!text still ok", again)
        )
    finally:
        again.close()


def test_an_answer_stays_shown_past_the_event_window(registry, monkeypatch):
    """Memory holds the transcript's tail. An answer whose card has aged
    out of it is still on disk, and that is where the check looks before
    a `result` that reads it again shows it a second time."""
    parent = registry.open("boss")
    asked = _turn(parent, ASK, registry)
    assert [e["name"] for e in asked if e["type"] == "delegate"] == ["boss.scout"]

    monkeypatch.setattr(session_mod, "MAX_EVENTS", 2)
    for _ in range(3):
        _turn(parent, "!text ok", registry)
    assert len(parent.events) <= 2
    assert not any(e.get("type") == "delegate" for e in parent.events)

    _turn(
        parent,
        '!tool sessions {"action": "result", "name": "scout"}\n!text ok',
        registry,
    )
    logged = session_mod._read_log(parent.log_path)
    results = [
        e["result"]
        for e in logged
        if e["type"] == "tool_end" and e.get("name") == "sessions"
    ]
    assert "Found it." in results[-1]
    assert [e["name"] for e in logged if e["type"] == "delegate"] == ["boss.scout"]


def test_a_swept_delegate_is_not_named(tmp_path):
    """The sweep at open takes a closed session's delegate through that
    session's call table, so its job reads expired there: no branch, no
    record, and no answer about a branch that is gone."""
    _asked_before_a_restart(tmp_path)

    registry = _tiny_ttl(tmp_path)  # sweeps at open, before boss opens
    try:
        parent = registry.open("boss")
        assert "boss.scout" not in registry._store.sessions()
        assert [job.status for job in parent.delegates.list()] == ["expired"]
        assert not any(
            e["type"] == "delegate" for e in _turn(parent, "!text ok", registry)
        )
    finally:
        registry.close()


# -- shutdown does not wait out a delegate ----------------------------------


def _blocks(entered):
    """A model whose turn never ends on its own.

    The wait is on the turn's own loop, so only a cancel arriving
    there ends it — which is exactly the thing under test, and a wait
    on a worker thread would outlive the loop it was started from.
    """

    async def reply():
        entered.set()
        await asyncio.Event().wait()
        yield "unreachable"

    return reply


def test_closing_the_registry_does_not_wait_out_a_delegates_turn(tmp_path):
    """Closing a session waits for its delegates' runs, so a delegate
    mid-turn would hold Ctrl-C for as many turns as it had left. The
    runs are stopped first."""
    entered = threading.Event()
    registry = sessions_mod.Registry(
        **loops.replying(_blocks(entered)),
        store=tmp_path,
        default_model="dummy",
    )
    parent = registry.open("boss")
    closed = False
    try:
        parent.delegates.ask("a task it will never finish", name="scout")
        assert entered.wait(20), "the delegate's turn never started"

        began = time.monotonic()
        registry.close()
        closed = True
        assert time.monotonic() - began < 10
    finally:
        if not closed:
            registry.close()

    # the child's own transcript records the cut
    log = (tmp_path / "events" / "boss.scout.jsonl").read_text()
    cut = [json.loads(line) for line in log.splitlines()]
    # ts is when it happened; the rest of the event is what matters here
    errors = [
        {k: v for k, v in e.items() if k != "ts"} for e in cut if e["type"] == "error"
    ]
    assert errors == [{"type": "error", "message": turns.STOPPED_AT_SHUTDOWN, "seq": 1}]
    assert cut[-1]["type"] == "done"  # the turn was closed out, not abandoned

    # and the job it belonged to resolved: stopped, as a cancel stops it
    [job] = parent.delegates.list()
    assert job.status == "killed"


def test_a_delegate_the_shutdown_stopped_is_named_after_the_restart(tmp_path):
    """A shutdown stops a run, and the stopped run's note says so: the
    parent's next turn after the restart hears that the task is
    outstanding, once, and the job is still there to resume."""
    entered = threading.Event()
    registry = sessions_mod.Registry(
        **loops.replying(_blocks(entered)),
        store=tmp_path,
        default_model="dummy",
    )
    try:
        parent = registry.open("boss")
        # the helper's own ask: the parent's turn would block on this
        # model too, and the record is what the studio's ask writes
        parent.delegates.ask("a task it never ends", name="scout")
        assert entered.wait(20), "the delegate's turn never started"
        assert "boss.scout" in _record(registry)
    finally:
        registry.close()

    reborn = _reborn(tmp_path)
    try:
        parent = reborn.open("boss")
        [job] = parent.delegates.list()
        assert job.status == "killed"

        events = _turn(parent, "where are we?", reborn)
        (note,) = [e for e in events if e["type"] == "delegate"]
        assert note["name"] == "boss.scout"
        assert note["status"] == "failed"
        assert "stopped before it answered" in note["text"]
        assert 'resume="boss.scout"' in note["text"]
        assert not any(
            e["type"] == "delegate" for e in _turn(parent, "!text ok", reborn)
        )
    finally:
        reborn.close()


def test_an_answer_a_shutdown_left_unread_arrives_after_the_restart(
    tmp_path, monkeypatch
):
    """A delegate resumed before its answer was read leaves that answer's
    note waiting, and the shutdown that stops the resumed run puts one
    of its own. The parent's next turn after the restart delivers both,
    once each: what it answered, then that the run after it stopped."""
    entered, hold = threading.Event(), threading.Event()

    async def held_rerun(plan):
        if hold.is_set() and any(u.startswith("[delegated by") for u in plan.users):
            entered.set()
            # on the turn's own loop, so the shutdown's cancel ends it
            await asyncio.Event().wait()

    loops.patch_reply(monkeypatch, held_rerun)
    registry = _reborn(tmp_path)
    try:
        parent = registry.open("boss")
        _answer_after_turn(parent, ASK_ASYNC, registry)
        hold.set()
        # the helper's own resume: a turn would collect the answer first
        parent.delegates.ask("!text Again.", resume="boss.scout")
        assert entered.wait(20), "the resumed run never started"
    finally:
        registry.close()
    hold.clear()

    reborn = _reborn(tmp_path)
    try:
        parent = reborn.open("boss")
        [job] = parent.delegates.list()
        assert job.status == "killed"

        events = _turn(parent, "where are we?", reborn)
        answered, stopped = [e for e in events if e["type"] == "delegate"]
        assert answered["name"] == stopped["name"] == "boss.scout"
        assert answered["status"] == "answered"
        assert "Found it." in answered["text"]
        assert stopped["status"] == "failed"
        assert "stopped before it answered" in stopped["text"]
        assert parent.answers() == []
        assert not any(
            e["type"] == "delegate" for e in _turn(parent, "!text ok", reborn)
        )
    finally:
        reborn.close()


def test_a_run_not_yet_recorded_is_listed_as_running(registry, monkeypatch):
    """The strip refreshes on the ask, which can come before the run has
    written its record, and an answer that waits for the human tells it
    nothing more. So a running job is listed from the moment it exists."""
    parent = registry.open("boss")
    entered, gate = threading.Event(), threading.Event()
    opened = registry.open_delegate

    def slow_open(*args, **kwargs):
        entered.set()
        assert gate.wait(20)
        return opened(*args, **kwargs)

    monkeypatch.setattr(registry, "open_delegate", slow_open)
    parent.delegates.ask("!text Found it.", name="scout")
    try:
        assert entered.wait(20), "the run never began opening its child"
        [row] = registry.delegate_rows("boss")
        assert row["name"] == "boss.scout"
        assert row["status"] == "running" and row["known"]
        assert row["task"] == "!text Found it." and not row["delivered"]
        assert registry.parent_of("boss.scout") is None  # no record yet
    finally:
        gate.set()
    _await_delegates(parent)
    [row] = registry.delegate_rows("boss")
    assert row["status"] == "answered"


def test_a_delegate_opened_as_shutdown_cancels_it_is_released(registry, monkeypatch):
    """Shutdown can cancel a run while a worker thread is still opening
    its child, and a thread cannot be stopped. The run waits it out, so
    the child it opened is released before the store closes rather
    than left open on a closed one."""
    parent = registry.open("boss")
    entered, gate = threading.Event(), threading.Event()
    opened = registry.open_delegate

    def slow_open(*args, **kwargs):
        entered.set()
        assert gate.wait(20)
        return opened(*args, **kwargs)

    released = []
    release = registry.release

    def tracking_release(name):
        released.append(name)
        release(name)

    monkeypatch.setattr(registry, "open_delegate", slow_open)
    monkeypatch.setattr(registry, "release", tracking_release)
    parent.delegates.ask("!text Found it.", name="scout")
    assert entered.wait(20), "the run never began opening its child"

    errors = []

    def close():
        try:
            registry.close()
        except BaseException as e:  # noqa: BLE001 - reported below
            errors.append(e)

    closer = threading.Thread(target=close)
    closer.start()
    deadline = time.monotonic() + 20
    while not registry.stopping and time.monotonic() < deadline:
        time.sleep(0.01)
    assert registry.stopping
    gate.set()
    closer.join(20)

    assert not closer.is_alive() and errors == []
    assert released == ["boss.scout"]
    assert registry._sessions == {}
    [job] = parent.delegates.list()
    assert job.status == "killed"


# -- an answer that lands mid-turn -------------------------------------------


ASK_A_SCOUT = (
    '!tool sessions {"action": "ask", "name": "scout", '
    '"task": "!text Found it."}\n'
    "!text Sent a scout."
)

WRITE_SOMETHING = (
    '!tool file_write {"path": "/workspace/looked.md", "content": "looking"}\n'
    "!text Had a look."
)


@pytest.fixture
def thinking_model(monkeypatch):
    """A model that takes half a second to decide on its first tool
    call, as every real one does. The dummy answers instantly, which
    closes a window a real session always has open: the stretch of a
    turn between the message and the first tool result, where a
    delegate can land."""

    async def slow_first_call(plan):
        if plan.calls:
            await asyncio.sleep(0.5)

    loops.patch_reply(monkeypatch, slow_first_call)


def test_an_answer_that_lands_mid_turn_is_delivered_once(
    registry, thinking_model, monkeypatch
):
    """A delegate that answers after a turn has begun reaches the
    parent THERE, appended to the next tool result, instead of waiting
    for the turn after. It is the same fact either way, so it is the
    same `delegate` event — and that event is the delivery record, so
    nothing carries the answer a second time."""
    # The scout answers only once let go. Left to itself it answers in
    # about a tenth of a second, which on a slow machine is before the
    # turn that asked for it has ended, and the answer then waits for
    # the next turn instead of landing inside it.
    release = threading.Event()

    async def held_scout(plan):
        if plan.text.startswith("[delegated by"):
            await asyncio.to_thread(release.wait, 30)

    loops.patch_reply(monkeypatch, held_scout)

    parent = registry.open("boss")
    _turn(parent, ASK_A_SCOUT, registry)
    # deliberately NOT awaited: the next turn begins while the scout is
    # still working, so the between-turns path has nothing to hand over
    # and the answer has to arrive mid-turn or not at all
    assert parent.answers() == []
    # let go now: it answers while the next turn's model is still
    # deciding on its first tool call
    release.set()

    events = _turn(parent, WRITE_SOMETHING, registry)
    kinds = [e["type"] for e in events]
    answer = next(e for e in events if e["type"] == "delegate")
    assert answer["name"] == "boss.scout"
    assert answer["status"] == "answered"
    # the studio's own framing, the one the between-turns path emits
    assert "not the person at the keyboard" in answer["text"]
    assert "Found it." in answer["text"]
    # mid-turn: after this turn's own message and its tool call, and
    # before the turn ends
    assert kinds.index("delegate") > kinds.index("tool_start")
    assert kinds.index("delegate") < kinds.index("done")

    # the tool box shows the tool's own output; the answer is its own event
    for event in events:
        if event["type"] == "tool_end":
            assert "---- inbox ----" not in event["result"]
    # the model read it where the transcript says it arrived
    carried = loops.notes_read(parent)
    assert len(carried) == 1
    assert "Found it." in carried[0]
    assert "the delegation mechanism speaking" in carried[0]

    # delivered once: the transcript says so, so nothing carries it again
    assert parent.answers() == []
    assert [r["delegates"] for r in registry.list() if r["name"] == "boss"] == [0]
    assert not any(e["type"] == "delegate" for e in _turn(parent, "!text ok", registry))


def test_a_follow_up_reaches_a_delegate_still_at_work(registry, tmp_path, monkeypatch):
    """`ask` with `resume` on a delegate still working sends the task
    into its run rather than refusing: the delegate reads it at its next
    tool result, its own transcript shows it arriving there, and the one
    answer it gives covers both."""
    release = threading.Event()

    async def held_scout(plan):
        if plan.calls and plan.text.startswith("[delegated by"):
            await asyncio.to_thread(release.wait, 30)

    loops.patch_reply(monkeypatch, held_scout)
    check = json.dumps({"code": "1"})
    parent = registry.open("boss")
    _turn(
        parent,
        _sessions_call(
            action="ask", name="scout", task=f"!tool run_python {check}\n!text Checked."
        ),
        registry,
    )
    [job] = parent.delegates.list()
    assert job.status == "running"

    events = _turn(
        parent,
        _sessions_call(action="ask", resume="scout", task="also check the logs"),
        registry,
    )
    (said,) = _tool_results(events, "sessions")
    assert said.startswith("sent to boss.scout")
    release.set()
    _await_delegates(parent)

    [job] = parent.delegates.list()
    assert job.status == "answered"
    assert [(ask.task, ask.state) for ask in job.asks] == [
        ("also check the logs", "read")
    ]
    log = (tmp_path / "events" / "boss.scout.jsonl").read_text().splitlines()
    child = [json.loads(line) for line in log]
    kinds = [e["type"] for e in child]
    (heard,) = [e for e in child if e["type"] == "interject"]
    assert "also check the logs" in heard["text"]
    # read with the tool call's result, ahead of the reply that answers
    assert kinds.index("tool_start") < kinds.index("interject") < kinds.index("text")

    events = _turn(parent, "what did the scout say?", registry)
    (delivered,) = [e for e in events if e["type"] == "delegate"]
    assert "Checked." in delivered["text"]


# -- waking: answers that arrive while nobody is talking ----------------------


def _wake(session, registry):
    """What the server's watcher does for an idle session, once: start a
    woken turn if one may start, and see it through."""
    since = session.next_seq

    async def go():
        started = await turns._maybe_wake(session, registry)
        if started:
            await session.turn_task
        return started

    started = asyncio.run(go())
    return started, [e for e in session.events if e.get("seq", -1) >= since]


def _idle_with_an_answer(registry, monkeypatch, wakes="10"):
    """A parent whose delegate answered after its turn ended: asked with
    waking off, so nothing has delivered the answer yet, then given a
    budget as a human message would."""
    parent = registry.open("boss")
    _answer_after_turn(parent, ASK_ASYNC, registry)
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", wakes)
    parent.human_spoke()
    return parent


def test_an_answer_wakes_an_idle_parent(registry, monkeypatch):
    """Nobody has to nudge the parent: the answer starts a turn, which
    opens with a `wake` event rather than a message of the human's."""
    parent = _idle_with_an_answer(registry, monkeypatch)
    started, events = _wake(parent, registry)
    assert started
    kinds = [e["type"] for e in events]
    assert kinds[0] == "wake"
    assert "user" not in kinds
    assert kinds.count("done") == 1
    answer = next(e for e in events if e["type"] == "delegate")
    assert answer["name"] == "boss.scout"
    # the model is sent the answer and the mechanism's note, nothing of
    # the human's (the dummy echoes what it was sent)
    reply = "".join(e["delta"] for e in events if e["type"] == "text")
    assert reply.startswith("dummy: [delegate `boss.scout` answered")
    sent = loops.sent(parent)
    assert "Found it." in sent
    assert sent.endswith(delegates.WAKE_MESSAGE)
    assert parent.wakes_left == 9

    # delivered once: nothing is left to wake for
    assert parent.answers() == []
    assert _wake(parent, registry) == (False, [])


def test_a_resumed_delegates_next_answer_wakes_the_parent_and_is_delivered(
    registry, monkeypatch
):
    """A delegate sent back with review feedback answers again under the
    SAME name. Its first answer's event in the transcript must not stand
    for the second: that one wakes the parent and is delivered, and the
    event says which run it came from."""
    parent = _idle_with_an_answer(registry, monkeypatch)
    _, events = _wake(parent, registry)
    (first,) = [e for e in events if e["type"] == "delegate"]
    assert "Found it." in first["text"]
    assert first["started"] <= first["finished"]

    resume = {"action": "ask", "resume": "boss.scout", "task": "!text Fixed it."}
    _answer_after_turn(
        parent,
        "!tool sessions " + json.dumps(resume) + "\n!text Sent it back.",
    )
    assert [note.answer.branch for note in parent.answers()] == ["boss.scout"]

    started, events = _wake(parent, registry)
    assert started
    (second,) = [e for e in events if e["type"] == "delegate"]
    assert "Fixed it." in second["text"]
    assert second["started"] > first["started"]
    # and delivered once
    assert parent.answers() == []
    assert _wake(parent, registry) == (False, [])


def test_an_answer_after_the_last_tool_call_wakes_the_same_chain(registry, monkeypatch):
    """The gap waking closes: an answer landing while the model writes
    its final reply has no tool result left to ride out on. The turn's
    own chain picks it up as soon as the turn ends."""
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", "10")
    parent = registry.open("boss")

    async def reply_once_answered(plan):
        if not plan.calls and "SLOW-REPLY" in plan.reply:
            deadline = time.monotonic() + 20
            while not parent.answers() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)

    loops.patch_reply(monkeypatch, reply_once_answered)
    events = _turn(
        parent,
        '!tool sessions {"action": "ask", "name": "scout", "task": "!text Found it."}\n'
        "!text SLOW-REPLY Sent a scout.",
        registry,
    )
    kinds = [e["type"] for e in events]
    assert kinds.count("done") == 2
    first_done = kinds.index("done")
    assert kinds[first_done + 1] == "wake"
    assert kinds.index("delegate") > first_done
    assert parent.wakes_left == 9


def test_a_stopped_or_errored_turn_is_not_followed_by_a_wake(registry, monkeypatch):
    """A turn the human stopped must stay stopped: an answer arriving
    afterwards waits for their next message instead of taking the stop
    back."""
    parent = _idle_with_an_answer(registry, monkeypatch)

    async def stopped(*args, **kwargs):
        return False

    # a turn stopped before it took the answer: it still waits
    monkeypatch.setattr(turns, "_take_reports", lambda session: [])
    monkeypatch.setattr(turns, "_one_turn", stopped)
    _turn(parent, "!text hi", registry)
    monkeypatch.undo()  # the real turn again, for what follows
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "tool")
    monkeypatch.setenv("NONTAINER_STUDIO_WSGIT", "1")
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", "10")
    assert parent.wake_ok is False
    assert not registry.may_wake(parent)
    assert _wake(parent, registry) == (False, [])

    parent.human_spoke()  # what /chat and /edit do
    assert registry.may_wake(parent)


def test_a_spent_wake_budget_leaves_answers_for_the_human_and_says_so(
    registry, monkeypatch
):
    parent = _idle_with_an_answer(registry, monkeypatch, wakes="1")
    parent.wakes_left = 0  # spent on an earlier answer
    started, events = _wake(parent, registry)
    assert not started
    assert [e["type"] for e in events] == ["notice"]
    assert "when you next write" in events[0]["text"]
    # said once
    assert _wake(parent, registry) == (False, [])
    # and the answer is still there for the human's next message
    assert parent.answers()


def test_with_waking_off_an_answer_waits_without_a_notice(registry, monkeypatch):
    """0 is the setting, not a budget that ran out, so nothing says one
    did; the answer waits for the human, as it did before waking."""
    parent = _idle_with_an_answer(registry, monkeypatch, wakes="0")
    assert _wake(parent, registry) == (False, [])
    assert parent.answers()


def test_a_delegate_is_never_woken(registry, monkeypatch):
    """A delegate's runner drives its turns to a reply on a budget of its
    own; a turn woken under it would run outside that budget."""
    parent = _idle_with_an_answer(registry, monkeypatch)
    monkeypatch.setattr(registry, "is_delegate", lambda name, manifest=None: True)
    assert not registry.may_wake(parent)


def test_a_woken_turn_with_nothing_left_to_deliver_runs_nothing(registry):
    parent = registry.open("boss")
    since = parent.next_seq
    assert asyncio.run(turns._one_turn(parent, None, registry)) is None
    assert [e for e in parent.events if e.get("seq", -1) >= since] == []


def _nested_ask() -> str:
    """The parent asks a scout and waits for it; the scout asks a
    deeper delegate of its own and replies that it is waiting."""
    inner = json.dumps({"action": "ask", "name": "deep", "task": "!text Deep result."})
    scout_task = f"!tool sessions {inner}\n!text Waiting on deep."
    outer = json.dumps(
        {"action": "ask", "name": "scout", "wait": True, "task": scout_task}
    )
    return f"!tool sessions {outer}\n!text Asked."


def test_a_delegate_waiting_on_its_own_delegate_is_woken_by_its_answer(
    registry, monkeypatch
):
    """The primer tells every agent to end its turn while its delegates
    work, delegates included. A delegate's reply is its answer, so the
    runner must not take "waiting" for one: it waits for the deeper
    answer, wakes the delegate with it, and its answer is the reply it
    gives then."""
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", "10")
    parent = registry.open("boss")
    result = _tool_results(_turn(parent, _nested_ask(), registry), "sessions")[0]
    # the woken turn's reply (the dummy echoes what it was sent, which
    # opens with the deeper delegate's answer), not "Waiting on deep."
    assert "dummy: [delegate `boss.scout.deep` answered" in result
    assert "Waiting on deep." not in result
    scout_events = registry.open("boss.scout").events
    assert [e["type"] for e in scout_events].count("wake") == 1


def test_a_delegate_out_of_wakes_says_its_answer_lacks_its_delegates(registry):
    """With waking off there is no turn to read the deeper answer in, so
    the reply comes back marked as written without it."""
    parent = registry.open("boss")
    result = _tool_results(_turn(parent, _nested_ask(), registry), "sessions")[0]
    assert "Waiting on deep." in result
    assert "`boss.scout.deep`" in result
    assert "written without their answers" in result


def test_the_listener_wakes_an_idle_parent_when_its_answer_lands(registry, monkeypatch):
    """No watcher polls every session: a session left idle with a
    delegate out listens to its own inbox, and the answer's note is the
    cue that wakes it."""
    parent = _idle_with_an_answer(registry, monkeypatch)

    async def go():
        turns.watch_reports(parent, registry)
        for _ in range(500):
            if parent.turn_task is not None:
                break
            await asyncio.sleep(0.01)
        await parent.turn_task
        await parent.report_watch

    since = parent.next_seq
    asyncio.run(go())
    kinds = [e["type"] for e in parent.events if e.get("seq", -1) >= since]
    assert kinds[0] == "wake" and "delegate" in kinds


def test_a_turn_looks_for_answers_once_it_lets_the_session_go(registry, monkeypatch):
    """An answer landing between the chain's last look and the lock's
    release finds the session busy and is passed over; the turn looks
    once more after it lets go."""
    looked = []

    async def maybe_wake(session, reg):
        looked.append((session.name, session.turn_lock.locked(), session.in_turn))
        return False

    monkeypatch.setattr(turns, "_maybe_wake", maybe_wake)
    parent = registry.open("boss")
    _turn(parent, "!text hi", registry)
    assert looked == [("boss", False, False)]


def test_an_answer_that_lands_during_a_reservation_wakes_once_it_is_free(
    registry, monkeypatch
):
    """A publish, restore or fork holds the session for a moment and,
    unlike a turn, looks for no answers when it lets go. The listener
    looks again until the reservation is over."""
    monkeypatch.setattr(turns, "RESERVED_RETRY", 0.05)
    parent = _idle_with_an_answer(registry, monkeypatch)

    async def go():
        parent.turn_lock.acquire()  # a reservation: no turn in it
        turns.watch_reports(parent, registry)
        await asyncio.sleep(0.2)
        assert parent.turn_task is None  # passed over while reserved
        parent.turn_lock.release()
        for _ in range(500):
            if parent.turn_task is not None:
                break
            await asyncio.sleep(0.01)
        await parent.turn_task
        await parent.report_watch

    since = parent.next_seq
    asyncio.run(go())
    kinds = [e["type"] for e in parent.events if e.get("seq", -1) >= since]
    assert kinds[0] == "wake" and "delegate" in kinds


def test_the_strip_rows_follow_a_delegate_from_asked_to_delivered(registry):
    """What the strip above the composer reads: the task, when it
    started, the delegate's last step while it runs, and whether its
    answer has reached the parent yet. The rail counts it as working
    meanwhile, because the parent's own turn has ended."""
    sleepy = json.dumps({"code": "import time; time.sleep(1.5)"})
    task = f"!tool run_python {sleepy}\n!text Slept on it."
    ask = json.dumps({"action": "ask", "name": "scout", "task": task})
    parent = registry.open("boss")
    _turn(parent, f"!tool sessions {ask}\n!text Sent a scout.", registry)

    def row():
        return next(
            r for r in registry.delegate_rows("boss") if r["name"] == "boss.scout"
        )

    deadline = time.monotonic() + 15
    while row()["step"] is None and time.monotonic() < deadline:
        time.sleep(0.02)
    running = row()
    assert running["status"] == "running"
    assert running["task"].startswith("!tool run_python")
    assert running["started"] and running["finished"] is None
    assert running["step"]["name"] == "run_python"
    assert "time.sleep" in running["step"]["args"]["code"]
    assert running["delivered"] is False
    assert [r["delegates_running"] for r in registry.list() if r["name"] == "boss"] == [
        1
    ]

    _await_delegates(parent)
    answered = row()
    assert answered["status"] == "answered"
    assert answered["finished"] and answered["step"] is None
    assert answered["delivered"] is False  # waking is off in this file
    assert [r["delegates_running"] for r in registry.list() if r["name"] == "boss"] == [
        0
    ]

    _turn(parent, "what did it say?", registry)
    assert row()["delivered"] is True


def test_a_step_is_trimmed_to_what_a_line_needs():
    """Polled every couple of seconds: long strings clipped, a long list
    kept only as its length, a large object dropped."""
    big = "x" * 5000
    trimmed = delegates._trim_args(
        {
            "path": "/a.md",
            "content": big,
            "actions": [{"click": big}] * 3,
            "blob": {"k": big},
        }
    )
    assert trimmed["path"] == "/a.md"
    assert len(trimmed["content"]) == 200 and trimmed["content"].endswith("…")
    assert trimmed["actions"] == [None, None, None]
    assert "blob" not in trimmed
    assert delegates._trim_args("not a dict") == "not a dict"


def test_a_stopped_delegate_s_chip_clears_once_its_note_is_read(registry):
    """A stopped job's answer is discarded, and the note that says so
    is what the parent reads in its place: its row waits for that note
    to be read, and no longer, or its chip would never clear."""
    sleepy = json.dumps({"code": "import time; time.sleep(1.5)"})
    task = f"!tool run_python {sleepy}\n!text Too late."
    ask = json.dumps({"action": "ask", "name": "scout", "task": task})
    parent = registry.open("boss")
    _turn(parent, f"!tool sessions {ask}\n!text Sent a scout.", registry)
    # `ask` returns before the delegate is opened, and a job cancelled
    # before its record is written never ran and is listed nowhere: the
    # cancel this test is about is one of a delegate that is out.
    _until(lambda: "boss.scout" in registry._manifest()["delegates"])
    parent.delegates.cancel("boss.scout")

    def row():
        return next(
            r for r in registry.delegate_rows("boss") if r["name"] == "boss.scout"
        )

    _until(lambda: row()["status"] == "killed" and parent.answers())
    assert row()["delivered"] is False
    events = _turn(parent, "!text ok", registry)
    (note,) = [e for e in events if e["type"] == "delegate"]
    assert "stopped before it answered" in note["text"]
    assert row()["delivered"] is True


def test_a_delegates_answer_is_its_final_reply_not_its_narration():
    """A model may narrate between tool calls ("Path is wrong; try
    relative."). Joining every word of the turn glued those notes,
    with no space between them, onto the front of the answer. The
    answer is what it wrote after its last tool call, or the last prose
    it wrote when the turn ended on one."""
    from types import SimpleNamespace

    from nontainer_studio.delegates import _reply

    def turn(*events):
        stamped = [dict(e, seq=i) for i, e in enumerate(events)]
        return SimpleNamespace(events=stamped, snapshot=lambda: list(stamped))

    narrated = turn(
        {"type": "user", "text": "build it"},
        {"type": "text", "delta": "Use top-level await."},
        {"type": "tool_start", "name": "terminal"},
        {"type": "tool_end", "name": "terminal"},
        {"type": "text", "delta": "Path is wrong; "},
        {"type": "text", "delta": "try relative."},
        {"type": "tool_start", "name": "terminal"},
        {"type": "tool_end", "name": "terminal"},
        {"type": "text", "delta": "The content is "},
        {"type": "text", "delta": "written and tested."},
        {"type": "done"},
    )
    assert _reply(narrated, 0) == ("The content is written and tested.", None)

    ended_on_a_tool = turn(
        {"type": "text", "delta": "Half done."},
        {"type": "tool_start", "name": "terminal"},
        {"type": "error", "message": "provider error"},
    )
    assert _reply(ended_on_a_tool, 0) == ("Half done.", "provider error")
    assert _reply(turn({"type": "tool_start"}), 0) == ("", None)


# -- a stop takes the turn's delegates with it --------------------------------

#: A minute of work that a stop can interrupt: a loop that checks in
#: every 10ms, so a stop that never reaches it shows as a minute.
SLOW_MINUTE = json.dumps(
    {"code": "import time\nfor i in range(6000):\n    time.sleep(0.01)\nprint('done')"}
)


def _studio(registry):
    from starlette.testclient import TestClient

    from nontainer_studio import server

    return TestClient(server.build_app(registry))


def _until_done(client, name, since, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events = client.get(f"/api/sessions/{name}/events?since={since}&wait=0").json()[
            "events"
        ]
        if any(e["type"] == "done" for e in events):
            return events
        time.sleep(0.05)
    stuck.report(f"{name}: no done within {timeout}s")
    raise AssertionError(f"{name}: no done within {timeout}s")


def _until(predicate, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    stuck.report("a condition never held")
    raise AssertionError("condition never held")


@pytest.mark.parametrize("interface", ["tool", "terminal"])
def test_a_stop_stops_the_delegate_the_turn_waits_on(registry, interface, monkeypatch):
    """A stop while the turn waits on its delegate ends the turn at once
    and the delegate's work with it: its job is stopped, its own
    running call interrupted, and both runs say why."""
    task = f"!tool run_python {SLOW_MINUTE}\n!text never said"
    ask = (
        "!tool sessions "
        + json.dumps({"action": "ask", "name": "scout", "wait": True, "task": task})
        + "\n!text never said either"
    )
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", interface)
    if interface == "terminal":
        ask = _terminal("ws-sessions ask --name scout --wait " + shlex.quote(task))
    with _studio(registry) as client:
        client.post("/api/sessions", json={"name": "boss"})
        boss = registry.get("boss")
        since = client.post("/api/sessions/boss/chat", json={"message": ask}).json()[
            "since"
        ]

        def scout_running():
            scout = registry.get("boss.scout")
            return scout is not None and scout.running_call is not None

        _until(scout_running)
        scout = registry.get("boss.scout")
        t0 = time.monotonic()
        assert client.post("/api/sessions/boss/cancel", json={}).status_code == 200
        events = _until_done(client, "boss", since)
        assert time.monotonic() - t0 < 15  # not the scout's minute

        notices = [e["text"] for e in events if e["type"] == "notice"]
        assert notices == ["stopping its delegate `scout`", "turn stopped"]
        assert [j.status for j in boss.delegates.list()] == ["killed"]
        # the scout's turn ended too, its call stopped rather than run out
        _until(lambda: not scout.busy, timeout=15)
        assert time.monotonic() - t0 < 20
        (scout_run,) = loops.stored_runs(scout)
        assert "stopped by the user" in scout_run.messages[-1].content
    (boss_run,) = loops.stored_runs(registry.open("boss"))
    assert "and with it its delegate `scout`" in boss_run.messages[-1].content


def test_a_stop_leaves_an_earlier_turns_delegate_at_work(registry):
    """A delegate asked for by a turn that has ended is no part of the
    one stopped, and goes on."""
    task = f"!tool run_python {SLOW_MINUTE}\n!text Done."
    ask = (
        "!tool sessions "
        + json.dumps({"action": "ask", "name": "scout", "task": task})
        + "\n!text Sent a scout."
    )
    with _studio(registry) as client:
        client.post("/api/sessions", json={"name": "boss"})
        boss = registry.get("boss")
        first = client.post("/api/sessions/boss/chat", json={"message": ask}).json()
        _until_done(client, "boss", first["since"])

        since = client.post(
            "/api/sessions/boss/chat",
            json={"message": f"!tool run_python {SLOW_MINUTE}\n!text never said"},
        ).json()["since"]
        _until(lambda: boss.running_call is not None)
        assert client.post("/api/sessions/boss/cancel", json={}).status_code == 200
        events = _until_done(client, "boss", since)

        assert [e["text"] for e in events if e["type"] == "notice"] == ["turn stopped"]
        assert [j.status for j in boss.delegates.list()] == ["running"]
        for job in boss.delegates.list():
            boss.delegates.cancel(job.name)  # done with it


def test_a_delegate_with_no_run_yet_is_cut_as_a_stop(monkeypatch):
    """A stopped delegate whose run has no id to cancel by in time is
    cut, and the cut says it was a stop."""
    from types import SimpleNamespace

    monkeypatch.setattr(delegates, "_RUN_ID_WAIT", 0.1)

    reasons = []

    class Driver:
        async def cancel(self, run_id, reason):
            reasons.append((run_id, reason))

    async def go():
        child = SimpleNamespace(run_id=None, cut_reason=None, driver=Driver())
        turn = asyncio.get_running_loop().create_future()
        await delegates._stop_turn(child, turn)
        return child, turn

    child, turn = asyncio.run(go())
    assert turn.cancelled()
    assert child.cut_reason == "stopped by the user"
    assert reasons == [(None, "stopped by the user")]  # where the run reads it


def test_a_turn_cut_for_a_stop_says_stopped_not_shut_down(registry):
    boss = registry.open("boss")
    nap = json.dumps({"code": "import time; time.sleep(0.5)"})

    async def go():
        boss.turn_lock.acquire()  # _run_turn releases it
        task = asyncio.ensure_future(
            turns._run_turn(boss, f"!tool run_python {nap}\n!text never said")
        )
        while boss.running_call is None:
            await asyncio.sleep(0.02)
        boss.cut_reason = "stopped by the user"
        await boss.driver.cancel(None, "stopped by the user")  # as _stop_turn does
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    assert boss.cut_reason is None  # spent
    kinds = [(e["type"], e.get("text") or e.get("message")) for e in boss.events]
    assert ("notice", "turn stopped") in kinds
    assert not any(kind == "error" for kind, _ in kinds)
    (run,) = loops.stored_runs(boss)
    assert "stopped by the user" in run.messages[-1].content


def _terminal(command):
    return "!tool terminal " + json.dumps({"command": command}) + "\n!text Done."


@pytest.mark.parametrize("method", ["merge", "checkout"])
def test_live_probe_scores_a_literal_handoff(registry, monkeypatch, method):
    from live_delegation import CONTENT, PATH, score

    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "terminal")
    parent = registry.open("boss")
    task = "!tool file_write " + json.dumps({"path": PATH, "content": CONTENT})
    # Use the primer's syntax, with a real scripted job instead of a model.
    example = prompts.TERMINAL_DELEGATION.splitlines()
    ask = next(line for line in example if line.startswith("ws-sessions ask --wait"))
    _turn(parent, _terminal(ask.replace("reviewer", "scout") + "\n" + task + "\nTASK"))
    monkeypatch.setattr("live_delegation.TASK", task)
    assert not score(registry, parent)[0]["retrieved"]
    command = (
        "merge boss.scout" if method == "merge" else "checkout boss.scout -- kite.txt"
    )
    _turn(parent, _terminal(f"ws-git {command} && cat kite.txt"))
    checks, transfer = score(registry, parent)
    assert transfer == method
    assert all(checks.values()), checks
    # Write identical bytes via a forked call. The parent file still
    # matches the answer but now a parent edit has occurred.
    if method == "merge":
        rewrite = _terminal("printf %s " + shlex.quote(CONTENT) + " > kite.txt")
    else:
        code = f"with open({PATH!r}, 'w') as f: f.write({CONTENT!r})"
        rewrite = "!tool run_python " + json.dumps({"code": code})
    _turn(parent, rewrite)
    checks, _ = score(registry, parent)
    assert checks["retrieved"] and not checks["no_parent_edit"]


def test_terminal_delegation_and_scheduling_share_the_terminal(registry, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "terminal")
    parent = registry.open("boss")
    assert "sessions" not in loops.tool_names(parent)
    _turn(parent, _terminal("ws-cron add --name check '@hourly' 'false | cat'"))
    rows = registry.schedule_registry.statuses(parent.name).schedules
    assert rows["check"].spec.command == "false | cat"
    events = _turn(parent, _terminal("ws-cron run check"))
    assert "exit code 1" in _tool_results(events, "terminal")[0]
    events = _turn(
        parent,
        _terminal("false | cat && ws-sessions ask --wait --name scout '!text Ready.'"),
    )
    assert "Ready." in _tool_results(events, "terminal")[0]
    assert len([e for e in events if e["type"] == "delegate"]) == 1


@pytest.mark.parametrize("setting", ["1", "true", " YES ", "on", "terminal"])
def test_terminal_delegation(registry, monkeypatch, setting):
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", setting)
    monkeypatch.delenv("NONTAINER_STUDIO_WSGIT")
    parent = registry.open("boss")
    assert parent.wsgit
    assert "sessions" not in loops.tool_names(parent)
    assert "ws-sessions --help" in loops.instructions(parent)
    assert "`sessions` tool" not in loops.instructions(parent)
    skill = registry._starter_files(commands=True, wsgit=True)[
        "starting-from-published/SKILL.md"
    ]
    assert b"ws-studio published" in skill and b"ws-sessions ask" in skill
    assert b"sessions action=" not in skill
    assert b"--inherit fresh" in skill and b"inherit=" not in skill

    app = _make_app(registry, registry.open("other"), "Activity")
    events = _turn(
        parent, _terminal("ws-sessions --help; ws-studio others; ws-studio published")
    )
    (said,) = _tool_results(events, "terminal")
    assert "usage: ws-sessions" in said and "other: Activity" in said
    assert app["origin"] in said and "boss:" not in said
    assert parent.ws.terminal("ws-studio others").exit_code != 0
    assert parent.ws.terminal("ws-sessions list").exit_code != 0
    with parent.ws.fork("plain") as fork:
        assert "ws-studio" not in fork.runtime.commands

    events = _turn(
        parent,
        _terminal(
            "echo '!text Proof.' | ws-sessions ask --name scout --wait - > reply"
        ),
    )
    kinds = [e["type"] for e in events]
    assert kinds.index("delegates_changed") < kinds.index("tool_end")
    (answer,) = [e for e in events if e["type"] == "delegate"]
    assert answer["name"] == "boss.scout" and "Proof." in answer["text"]
    assert answer["started"] == parent.delegates.list()[0].started
    assert not parent.answers()
    assert "Proof." in parent.ws.files.read("/workspace/reply").decode()
    events = _turn(parent, _terminal("ws-sessions result scout; ws-sessions pin scout"))
    assert "Proof." in _tool_results(events, "terminal")[0]
    assert not any(e["type"] == "delegate" for e in events)
    assert registry.delegate_rows("boss")[0]["pinned"]


@pytest.mark.parametrize("mode", ["off", "tool", "terminal"])
def test_terminal_directory_includes_hidden_cold_peers_and_excludes_delegates(
    registry, monkeypatch, mode
):
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", mode)
    monkeypatch.delenv("NONTAINER_STUDIO_WSGIT")
    if mode != "terminal":
        monkeypatch.setenv("NONTAINER_STUDIO_DIRECTORY", "on")
    reader = registry.open("reader")
    peer = registry.open(".memory")
    _turn(peer, "!text Reviewed the calendar.")
    registry._store_generated_title(
        peer,
        summaries_mod.SessionSummary("Memory", "Keeps shared notes."),
        peer.next_seq,
        1,
        peer.summary_epoch,
    )
    fork = registry.fork(peer, conversation="fresh")
    child = registry.open_delegate("reader", "reader.child")
    assert "ws-sessions directory" not in loops.instructions(child)
    denied = _turn(child, _terminal("ws-sessions directory"))
    assert next(e for e in denied if e["type"] == "tool_end")["is_error"]
    registry.release(".memory")
    _turn(reader, _terminal("ws-sessions directory --jsonl > peers"))
    rows = {
        row["session"]: row
        for row in map(json.loads, reader.ws.files.read("peers").splitlines())
    }
    assert set(rows) == {"reader", ".memory", fork.name}
    memory = rows[".memory"]
    assert memory["hidden"] and memory["activity"]
    assert memory["title"] == "Memory"
    assert memory["description"] == "Keeps shared notes."
    assert registry.get(".memory") is None
    if mode == "off":
        assert not reader.wsgit and "sessions" not in loops.tool_names(reader)
        for command in ("ws-sessions ask test", "ws-sessions send .memory test"):
            events = _turn(reader, _terminal(command))
            assert next(e for e in events if e["type"] == "tool_end")["is_error"]
        assert not reader.delegates.list()


def test_terminal_directory_can_be_disabled(registry, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "terminal")
    monkeypatch.setenv("NONTAINER_STUDIO_DIRECTORY", "off")
    reader = registry.open("reader")
    assert "ws-sessions directory" not in loops.instructions(reader)
    events = _turn(reader, _terminal("ws-sessions directory"))
    assert next(e for e in events if e["type"] == "tool_end")["is_error"]


@pytest.mark.parametrize("interface", ["off", "invalid", "tool"])
def test_non_terminal_modes_withhold_delegation_commands(
    registry, monkeypatch, interface
):
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", interface)
    parent = registry.open("boss")
    assert ("sessions" in loops.tool_names(parent)) == (interface == "tool")
    assert "ws-sessions" not in loops.instructions(parent)
    for command in ("ws-sessions ask --name scout test", "ws-studio others"):
        events = _turn(parent, _terminal(command))
        assert next(e for e in events if e["type"] == "tool_end")["is_error"]
    assert not parent.delegates.list()


def test_terminal_delegation_after_a_tool_conversation(tmp_path, monkeypatch):
    before = _reborn(tmp_path)
    try:
        parent = before.open("boss")
        task = _sessions_call(action="ask", name="leaf", task="!text First.", wait=True)
        _turn(parent, _sessions_call(action="ask", name="mid", task=task, wait=True))
        previous = _run_ids(before, "boss.mid")
        assert previous
    finally:
        before.close()

    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "on")
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_DEPTH", "1")
    registry = _reborn(tmp_path)
    try:
        mid = registry.open("boss.mid")
        assert registry.at_depth_cap(mid.name)
        assert "sessions" not in loops.tool_names(mid)
        events = _turn(
            mid, _terminal("ws-sessions ask --fork-from boss --name extra test")
        )
        assert "refused" in _tool_results(events, "terminal")[0]
        assert not registry._store.exists("boss.mid.extra")
        assert not any(j.name.endswith(".extra") for j in mid.delegates.list())
        events = _turn(
            mid, _terminal("ws-sessions ask --resume leaf --wait '!text Again.'")
        )
        assert "Again." in _tool_results(events, "terminal")[0]
        assert [e["name"] for e in events if e["type"] == "delegate"] == [
            "boss.mid.leaf"
        ]
        assert _run_ids(registry, mid.name) == previous + [
            r.run_id for r in loops.stored_runs(mid)[-2:]
        ]
        assert any("First." in text for text in loops.tool_results(mid))
    finally:
        registry.close()


@pytest.fixture(params=["sessions", "terminal"])
def delegation_tool(request, monkeypatch):
    monkeypatch.setenv(
        "NONTAINER_STUDIO_SESSIONS", "tool" if request.param == "sessions" else "on"
    )
    monkeypatch.delenv("NONTAINER_STUDIO_WSGIT")
    return request.param


def _delegation_script(tool, command, **args):
    if tool == "terminal":
        return _terminal("ws-sessions " + command)
    return _sessions_call(**args)


def test_delegation_resume_and_merge(registry, delegation_tool):
    parent = registry.open("boss")

    def call(command, **args):
        script = _delegation_script(delegation_tool, command, **args)
        events = _turn(parent, script, registry)
        (result,) = _tool_results(events, delegation_tool)
        return result, [e["name"] for e in events if e["type"] == "delegate"]

    first = "!text Ready."
    result, answers = call(
        f"ask --name scout --wait {shlex.quote(first)}",
        action="ask",
        name="scout",
        wait=True,
        task=first,
    )
    assert "Ready." in result and answers == ["boss.scout"]
    result, answers = call(
        f"ask --resume scout --wait {shlex.quote(WRITE_A_NOTE)}",
        action="ask",
        resume="scout",
        wait=True,
        task=WRITE_A_NOTE,
    )
    assert "Wrote the note." in result and answers == ["boss.scout"]
    assert "ws-git merge boss.scout" in result
    assert [job.name for job in parent.delegates.list()] == ["boss.scout"]
    result, answers = call("result scout", action="result", name="scout")
    assert "Wrote the note." in result and not answers
    assert not parent.ws.files.fs.exists("/workspace/from_delegate.md")
    merged = _turn(parent, _terminal("ws-git merge boss.scout"), registry)
    assert (
        parent.ws.files.fs.read("/workspace/from_delegate.md") == b"delegate was here"
    )
    assert not any(e["type"] == "delegate" for e in merged)
    assert not parent.answers()


def test_delegation_wait_gives_way_to_a_person(registry, monkeypatch, delegation_tool):
    release = threading.Event()
    entered = threading.Event()

    async def hold_child(plan):
        if plan.text.startswith("[delegated by"):
            entered.set()
            await asyncio.to_thread(release.wait, 20)

    loops.patch_reply(monkeypatch, hold_child)
    with _studio(registry) as client:
        client.post("/api/sessions", json={"name": "boss"})
        parent = registry.get("boss")
        ask = _delegation_script(
            delegation_tool,
            "ask --name scout --wait '!text Later.'",
            action="ask",
            name="scout",
            wait=True,
            task="!text Later.",
        )
        url = "/api/sessions/boss/chat"
        since = client.post(url, json={"message": ask}).json()["since"]
        try:
            assert entered.wait(10)
            assert client.post(url, json={"message": "Progress?"}).status_code == 202
            events = _until_done(client, "boss", since, timeout=12)
            assert "stopped waiting" in _tool_results(events, delegation_tool)[0]
            assert [e["text"] for e in events if e["type"] == "interject"] == [
                "Progress?"
            ]
            assert not any(e["type"] == "delegate" for e in events)
            assert registry.delegate_rows("boss")[0]["status"] == "running"
            for command, args, expected in (
                ("list", {"action": "list"}, "boss.scout"),
                (
                    "result scout",
                    {"action": "result", "name": "scout"},
                    "still running",
                ),
            ):
                script = _delegation_script(delegation_tool, command, **args)
                since = client.post(url, json={"message": script}).json()["since"]
                events = _until_done(client, "boss", since)
                assert expected in _tool_results(events, delegation_tool)[0]
                assert not any(e["type"] == "delegate" for e in events)
        finally:
            release.set()
        _await_delegates(parent)
        since = client.post(url, json={"message": "!text yes"}).json()["since"]
        events = _until_done(client, "boss", since)
        (answer,) = [e for e in events if e["type"] == "delegate"]
        assert "Later." in answer["text"]
        assert not parent.answers()


def test_terminal_delegation_cancel_reports_once(registry, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "terminal")
    # Keep both parent turns and the delegate on the server loop. The
    # synchronous _turn helper closes its loop after each message, even
    # while the scout is still running. Bound the wait for each reply.
    with _studio(registry) as client:
        client.post("/api/sessions", json={"name": "boss"})
        parent = registry.get("boss")

        def chat(message):
            response = client.post("/api/sessions/boss/chat", json={"message": message})
            return _until_done(client, "boss", response.json()["since"], timeout=20)

        task = shlex.quote(f"!tool run_python {SLOW_MINUTE}\n!text Never.")
        events = chat(_terminal("ws-sessions ask --name scout " + task))
        assert "boss.scout" in _tool_results(events, "terminal")[0]

        # The registry publishes a session before its turn starts and releases
        # it when the turn ends. Cancel an actual call, and surface an early
        # worker failure instead of polling for a session that has gone away.
        def running():
            (job,) = parent.delegates.list()
            assert job.status == "running", _tool_results(
                registry.open(job.name).events, "run_python"
            )
            scout = registry.get("boss.scout")
            return scout is not None and any(
                c.running and c.tool == "run_python" for c in scout.call_table.calls()
            )

        _until(running)
        started = time.monotonic()
        events = chat(_terminal("ws-sessions cancel scout"))
        assert "cancelled" in _tool_results(events, "terminal")[0]
        if not any(e["type"] == "delegate" for e in events):
            _await_delegates(parent)
            events += chat("!text ok")
        assert time.monotonic() - started < 20  # not the scout's minute
        (answer,) = [e for e in events if e["type"] == "delegate"]
        assert answer["status"] == "failed" and "stopped" in answer["text"]
        assert parent.delegates.list()[0].status == "killed"
        assert not parent.answers()


def test_terminal_delegation_after_terminal_row_trim(registry, monkeypatch):
    """Call-table retention can drop the outer call before ToolEnded."""
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "terminal")
    parent = registry.open("boss")
    get = parent.call_table.get

    def trimmed(call_id):
        row = get(call_id)
        if row.tool == "terminal" and not row.running:
            raise KeyError(call_id)
        return row

    monkeypatch.setattr(parent.call_table, "get", trimmed)
    events = _turn(parent, _terminal("ws-sessions ask --wait '!text Trimmed.'"))
    (answer,) = [e for e in events if e["type"] == "delegate"]
    assert "Trimmed." in answer["text"]
    assert not parent.answers()


@pytest.mark.agno_only("Agno can replay pre-hooks during acontinue_run")
def test_agno_continuation_keeps_the_terminal_answer(registry, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "terminal")
    parent = registry.open("boss")
    toolkit = parent.driver.agent.tools[0]
    begin = toolkit.begin_turn
    started = []

    def record(**kwargs):
        started.append(parent.ws.turns.current.resume)
        begin(**kwargs)

    monkeypatch.setattr(toolkit, "begin_turn", record)
    ask = _terminal("ws-sessions ask --name scout --wait '!text Proof.'")
    events = _turn(parent, ask + "\n!fail provider overloaded")
    assert any(e["type"] == "notice" and "resuming" in e["text"] for e in events)
    assert [e["name"] for e in events if e["type"] == "delegate"] == ["boss.scout"]
    assert "Proof." in loops.tool_results(parent)[0]
    assert not parent.answers()
    _turn(parent, "!text Next.")
    assert started == [False, False]
