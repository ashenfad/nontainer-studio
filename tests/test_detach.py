"""Calls that come back early: each call the agent's tools run goes on a
fork of the session, a call the person speaks over comes back still
running so the agent can answer them, and how it ended reaches the
agent as a report that wakes the session if it is idle by then."""

import asyncio
import dataclasses
import json
import struct
import time
import zlib
from types import SimpleNamespace

import pytest
from nontainer.inbox import WAKE_HINT, Note, NoteImage
from nontainer.turns import DeliveredNote
from starlette.testclient import TestClient

from nontainer_studio import delegates, server, turns
from nontainer_studio import sessions as sessions_mod

SLOW_CALL = (
    "!tool run_python "
    + json.dumps({"code": "import time; time.sleep(4); print('slept well')"})
    + "\n!text Started it."
)


@pytest.fixture
def scripted(loop, tmp_path):
    """The real stack on either loop, with only the model scripted."""
    from nontainer_studio.dummy import DummyModel

    registry = sessions_mod.Registry(
        model_factory=lambda spec=None: DummyModel(),
        store=tmp_path,
        default_model="dummy",
    )
    with TestClient(server.build_app(registry)) as client:
        yield client, registry
    registry.close()


@pytest.fixture
def registry(tmp_path):
    """A real registry, for what needs no turn run."""
    from nontainer_studio.dummy import DummyModel

    registry = sessions_mod.Registry(
        model_factory=lambda spec=None: DummyModel(),
        store=tmp_path,
        default_model="dummy",
    )
    yield registry
    registry.close()


def _events(client, name: str, since: int = 0) -> list[dict]:
    return client.get(f"/api/sessions/{name}/events?since={since}&wait=0").json()[
        "events"
    ]


def _await(predicate, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("condition never held")


def _dones(events: list[dict]) -> int:
    return sum(e["type"] == "done" for e in events)


def test_a_call_spoken_over_comes_back_and_its_end_wakes_the_session(scripted):
    """The person asks something while a long call runs: the call comes
    back still running, the agent reads the message with it and the
    turn ends, and when the call ends its report starts a woken turn —
    a `report` in the transcript, never words of the person's."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    started = client.post("/api/sessions/s1/chat", json={"message": SLOW_CALL})
    since = started.json()["since"]
    _await(lambda: any(e["type"] == "tool_start" for e in _events(client, "s1", since)))
    queued = client.post("/api/sessions/s1/chat", json={"message": "how is it going?"})
    assert queued.status_code == 202

    _await(lambda: _dones(_events(client, "s1", since)) >= 1)
    first = _events(client, "s1", since)
    (tool_end,) = [e for e in first if e["type"] == "tool_end"]
    assert "is still running" in tool_end["result"]
    assert WAKE_HINT in tool_end["result"]
    assert [e["text"] for e in first if e["type"] == "interject"] == [
        "how is it going?"
    ]

    _await(lambda: _dones(_events(client, "s1", since)) >= 2)
    events = _events(client, "s1", since)
    kinds = [e["type"] for e in events]
    assert kinds.count("wake") == 1
    after_wake = events[kinds.index("wake") :]
    (report,) = [e for e in events if e["type"] == "report"]
    assert report in after_wake
    assert report["label"] == "ws-ps"
    assert "slept well" in report["text"]
    # the person said one thing, once
    assert [e for e in events if e["type"] == "user"] == [events[0]]
    assert session.inbox.pending() == []
    assert not session.calls_running()
    assert session.wakes_left == turns._delegate_wakes() - 1


def test_a_call_nobody_speaks_over_returns_its_own_result(scripted):
    """With nobody speaking, nothing changes: the call returns its
    result, its change lands, and no report follows."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    started = client.post(
        "/api/sessions/s1/chat",
        json={
            "message": "!tool run_python "
            + json.dumps({"code": "open('/workspace/out.txt', 'w').write('hi')"})
            + "\n!text Wrote it."
        },
    )
    since = started.json()["since"]
    _await(lambda: _dones(_events(client, "s1", since)) >= 1)
    events = _events(client, "s1", since)
    assert not any(e["type"] in ("report", "wake") for e in events)
    assert registry.get("s1").ws.files.fs.read("/workspace/out.txt") == b"hi"


def test_a_delegate_s_calls_never_come_back_early(registry):
    """A delegate's runner takes the turn that ends as its answer, so a
    call still running then would report to a delegate nobody wakes."""
    session = registry.open("s1")
    spec = registry._driver_spec("s1", session.ws, session.runtime)
    assert spec.detach is True
    registry.is_delegate = lambda name, manifest=None: name == "s1"
    spec = registry._driver_spec("s1", session.ws, session.runtime)
    assert spec.detach is False


def test_detaching_follows_its_setting(registry, monkeypatch):
    """`NONTAINER_STUDIO_DETACH` sets the grace window in seconds, or
    turns detaching off; unset or unparseable, nontainer's own window
    holds."""
    from nontainer_studio.config import detach_setting

    session = registry.open("s1")
    for raw, want in (("", True), ("0.5", 0.5), ("off", False), ("0", False)):
        monkeypatch.setenv("NONTAINER_STUDIO_DETACH", raw)
        assert detach_setting() == want
        assert registry._driver_spec("s1", session.ws, session.runtime).detach == want
    for raw in ("soon", "-2"):
        monkeypatch.setenv("NONTAINER_STUDIO_DETACH", raw)
        assert detach_setting() is True


def test_a_report_reads_as_a_report_not_the_person_speaking():
    """A note the workspace sent about a call is a `report`; a note the
    person queued is an `interject`."""
    report = DeliveredNote(
        id="call-t2-end.abc",
        text="Call t2 (terminal: make) finished after 9s. Its result:\nok",
        kind="mechanism",
        label="ws-ps",
    )
    assert turns._delivery_event(report) == {
        "type": "report",
        "id": "call-t2-end.abc",
        "label": "ws-ps",
        "text": report.text,
        "images": 0,
    }
    said = DeliveredNote(id="n1", text="hello")
    assert turns._delivery_event(said)["type"] == "interject"


def test_taking_what_waits_parts_the_person_from_the_reports(registry):
    """The turn chain takes the inbox at once: what the person queued is
    the turn's message, and reports go ahead of it."""
    session = registry.open("s1")
    session.inbox.put(
        "Call t1 (terminal: ls) finished.", kind="mechanism", label="ws-ps"
    )
    queued = session.inbox.put("and then?")
    message, from_queue, reports = turns._take_waiting(session)
    assert message == "and then?"
    assert from_queue == [queued.id]
    assert [n.text for n in reports] == ["Call t1 (terminal: ls) finished."]
    assert session.inbox.pending() == []
    assert session.inbox.delivered() == []


def test_a_report_may_wake_an_idle_session(registry):
    """A report waiting wakes a session as a delegate's answer does, on
    the same budget, and not once the human stopped it."""
    session = registry.open("s1")
    assert not registry.may_wake(session)
    session.inbox.put(
        "Call t1 (terminal: ls) finished.", kind="mechanism", label="ws-ps"
    )
    assert registry.may_wake(session)
    session.wake_ok = False
    assert not registry.may_wake(session)
    session.wake_ok = True
    session.wakes_left = 0
    assert not registry.may_wake(session)


def test_a_stop_kills_the_calls_its_turn_left_running(registry):
    """The stop button ends what the turn set going: a call its turn
    attempt started that still runs is killed, so nothing it changes
    lands, and one on its way starts nothing. One an earlier turn
    started goes on."""
    from nontainer import ScopeClosed

    session = registry.open("s1")
    table = session.call_table
    earlier = table.start("terminal", "python train.py", scope="turn-a", run="r1")
    this_turn = table.start(
        "run_python", "import time; time.sleep(60)", scope="turn-b", run="r2"
    )
    turns._close_scope(session, "turn-b")
    assert this_turn.killed
    assert not earlier.killed
    with pytest.raises(ScopeClosed):
        table.start("terminal", "ls", scope="turn-b", run="r2")


def test_a_stop_closes_the_open_turns_scope(registry):
    """The stop reads the scope off the turn open on the workspace, so a
    call its turn starts after the stop is refused."""
    from nontainer import ScopeClosed

    session = registry.open("s1")

    class Driver:
        async def cancel(self, run_id, reason):
            pass

    session.driver = Driver()
    turn = session.ws.turns.begin("r1")
    try:
        asyncio.run(turns.stop(session))
        with pytest.raises(ScopeClosed):
            session.call_table.start("terminal", "ls", scope=turn.scope)
    finally:
        turn.end("cancelled")


def test_a_report_waiting_goes_with_the_person_s_next_message(registry):
    """A report that could not wake the session (waking off, or spent)
    goes to the model with the person's next message, ahead of it, as a
    `report` in the transcript."""
    from nontainer_studio.drivers import AgnoDriver

    registry.retitle = lambda session: None
    session = registry.open("s1")
    agent = _Seeing()
    session.driver = AgnoDriver(agent, session.inbox, "s1")
    session.inbox.put(
        "Call t1 (terminal: python train.py) finished. Its result:\nloss 0.1",
        kind="mechanism",
        label="ws-ps",
    )
    session.turn_lock.acquire()
    asyncio.run(turns._run_turn(session, "what's new?", registry))

    ((message, _),) = agent.runs
    assert message.index("loss 0.1") < message.index("what's new?")
    (report,) = [e for e in session.snapshot() if e["type"] == "report"]
    assert "loss 0.1" in report["text"]
    assert session.inbox.pending() == []


def test_taking_reports_leaves_what_the_person_queued(registry):
    """The person's turn takes the reports alone: what they queued while
    it starts stays queued, for the turn's tool results or the turn
    after."""
    session = registry.open("s1")
    session.inbox.put(
        "Call t1 (terminal: ls) finished.", kind="mechanism", label="ws-ps"
    )
    queued = session.inbox.put("and then?")
    reports = turns._take_reports(session)
    assert [n.text for n in reports] == ["Call t1 (terminal: ls) finished."]
    assert [n.id for n in session.inbox.pending()] == [queued.id]
    assert session.inbox.delivered() == []
    assert turns._take_reports(session) == []


def test_an_edit_unsays_the_calls_its_cut_turns_started(registry, monkeypatch):
    """Rewinding past a turn unsays the calls it started: one still
    running is stopped quietly, and what any of them reported is
    withdrawn instead of waking the session. A call an earlier turn
    started goes on, and what the person queued stays."""
    monkeypatch.setattr(sessions_mod, "UNSAY_WAIT", 0.1)
    session = registry.open("s1")
    table = session.call_table
    earlier = table.start("terminal", "python train.py", scope="turn-a", run="r1")
    running = table.start(
        "run_python", "import time; time.sleep(60)", scope="turn-b", run="r2"
    )
    ended = table.start("terminal", "ls", scope="turn-b", run="r2")
    ended.finish("done", output="ok", detached=True)
    table.reconcile()  # puts the note a detached call's end owes
    assert [n.call for n in session.reports()] == [ended.id]
    queued = session.inbox.put("and then?")

    unsaid = registry.unsay_runs(session, ["r2"])
    assert unsaid == [running.id]
    assert running.killed
    assert not earlier.killed
    assert table.get(ended.id).quiet
    assert [n.id for n in session.inbox.pending()] == [queued.id]
    assert session.reports() == []
    assert not registry.may_wake(session)
    message, _, reports = turns._take_waiting(session)
    assert message == "and then?"
    assert reports == []


def test_an_edit_stops_a_call_the_rewound_turn_left_running(scripted):
    """The person speaks over a long call, then edits the message that
    started it: the call is killed before the checkout, its change never
    lands, and its end neither wakes the session nor shows as a
    report."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    slow_write = (
        "!tool run_python "
        + json.dumps(
            {
                "code": "import time; time.sleep(4); "
                "open('/workspace/late.txt', 'w').write('late')"
            }
        )
        + "\n!text Started it."
    )
    started = client.post("/api/sessions/s1/chat", json={"message": slow_write})
    since = started.json()["since"]
    _await(lambda: any(e["type"] == "tool_start" for e in _events(client, "s1", since)))
    client.post("/api/sessions/s1/chat", json={"message": "how is it going?"})
    _await(lambda: _dones(_events(client, "s1", since)) >= 1)
    (call,) = [c for c in session.call_table.calls() if c.running]

    seq = next(e["seq"] for e in session.snapshot() if e["type"] == "user")
    edited = client.post(
        "/api/sessions/s1/edit", json={"seq": seq, "message": "!text Never mind."}
    )
    assert edited.status_code == 200
    after = edited.json()["since"]
    _await(lambda: _dones(_events(client, "s1", after)) >= 1)
    time.sleep(1)  # past the moment the call would have reported

    assert session.call_table.get(call.id).state == "killed"
    assert session.call_table.get(call.id).quiet
    events = _events(client, "s1", after)
    assert not any(e["type"] in ("report", "wake") for e in events)
    assert session.inbox.pending() == []
    assert not session.ws.files.fs.exists("/workspace/late.txt")


class _Blocks:
    """A host object whose call blocks in the host, where a stop can't
    cut it short (a sandboxed ``time.sleep`` ends on a stop)."""

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def test_a_stop_leaves_a_call_an_earlier_turn_left_running(scripted, monkeypatch):
    """A call spoken over runs on after its turn. Stopping a later turn
    kills that turn's own call, even one that keeps the stop waiting,
    and the earlier one still ends on its own. Its report waits for the
    person: a stopped session is not woken."""
    monkeypatch.setattr(
        sessions_mod, "_agent_host_objects", lambda: {"blocks": _Blocks()}
    )
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    long_call = (
        "!tool run_python "
        + json.dumps({"code": "import time; time.sleep(8); print('slept well')"})
        + "\n!text Started it."
    )
    started = client.post("/api/sessions/s1/chat", json={"message": long_call})
    since = started.json()["since"]
    _await(lambda: any(e["type"] == "tool_start" for e in _events(client, "s1", since)))
    client.post("/api/sessions/s1/chat", json={"message": "how is it going?"})
    _await(lambda: _dones(_events(client, "s1", since)) >= 1)
    (earlier,) = [c for c in session.call_table.calls() if c.running]

    again = client.post(
        "/api/sessions/s1/chat",
        json={"message": '!tool run_python {"code": "blocks.sleep(3)"}'},
    )
    after = again.json()["since"]
    _await(lambda: len([c for c in session.call_table.calls() if c.running]) == 2)
    assert client.post("/api/sessions/s1/cancel", json={}).status_code == 200
    _await(lambda: _dones(_events(client, "s1", after)) >= 1)
    (later,) = [c for c in session.call_table.calls() if c.id != earlier.id]
    _await(lambda: session.call_table.get(later.id).state == "killed")

    _await(lambda: not session.call_table.get(earlier.id).running)
    assert session.call_table.get(earlier.id).state == "done"
    _await(lambda: bool(session.reports()))
    (report,) = session.reports()
    assert "slept well" in report.text


def test_a_stop_cancels_the_run_before_it_kills_the_calls(registry, monkeypatch):
    """A killed call returns at once: the run must be cancelled by then,
    or it reads the result and goes on as though nobody stopped it."""
    session = registry.open("s1")
    order = []

    class Driver:
        async def cancel(self, run_id, reason):
            order.append("cancel")

    session.driver = Driver()
    monkeypatch.setattr(
        turns, "_close_scope", lambda session, scope: order.append("kill")
    )
    asyncio.run(turns.stop(session))
    assert order == ["cancel", "kill"]


def _listen(session, registry, monkeypatch) -> list:
    """Run the idle session's listener to its end; the wakes it asked for."""
    woken = []

    async def wake(session, registry):
        woken.append(session.name)
        return True

    monkeypatch.setattr(turns, "_maybe_wake", wake)
    asyncio.run(turns._wake_on_reports(session, registry))
    return woken


def test_a_delegate_s_run_owes_its_note_until_it_is_put(registry):
    """nontainer records a delegate's run as ended a moment before it
    puts the note with its answer, so a row not yet noted still counts
    as work out: the listener keeps listening for it."""
    session = registry.open("s1")
    table = session.call_table
    live = table.start("terminal", "make")
    live.finish("done", output="ok")
    assert not session.calls_running()  # a call returned, nothing owed

    def as_delegate_run(rows, read):
        call = rows.calls[live.id]
        rows.calls[live.id] = dataclasses.replace(call, child="s1.kid", noted=False)
        return None, {}, set()

    table.records.change(as_delegate_run)
    assert session.calls_running()

    def noted(rows, read):
        call = rows.calls[live.id]
        rows.calls[live.id] = dataclasses.replace(call, noted=True)
        return None, {}, set()

    table.records.change(noted)
    assert not session.calls_running()


def test_a_lost_call_s_note_wakes_the_session(registry, monkeypatch):
    """Reading the call table is what marks a call lost and puts the
    note about it, so the listener looks for reports after reading."""
    session = registry.open("s1")

    def read_table():
        session.inbox.put("Call t1 (terminal: make) was lost.", kind="mechanism")
        return False

    session.calls_running = read_table
    assert _listen(session, registry, monkeypatch) == ["s1"]


def test_with_nothing_to_report_the_listener_ends(registry, monkeypatch):
    """No call running and nothing owed: it ends at once."""
    session = registry.open("s1")
    session.calls_running = lambda: False
    started = time.monotonic()
    assert _listen(session, registry, monkeypatch) == []
    assert time.monotonic() - started < 2


def test_a_session_opened_with_calls_still_running_listens_for_them(tmp_path):
    """A server that stopped while a call ran leaves its row running.
    The session opened afterwards listens, so the note nontainer puts
    once it marks the call lost wakes it, with nobody having written."""
    from nontainer_studio.dummy import DummyModel

    def studio():
        return sessions_mod.Registry(
            model_factory=lambda spec=None: DummyModel(),
            store=tmp_path,
            default_model="dummy",
        )

    first = studio()
    first.open("s1")
    first.close()

    registry = studio()
    try:
        with TestClient(server.build_app(registry)) as client:
            stopped_server = registry._store.calls("s1")
            live = stopped_server.start("terminal", "python train.py")
            session = registry.open("s1")
            _await(lambda: session.report_watch is not None)
            session.inbox.put(
                "Call t1 (terminal: python train.py) was lost.",
                kind="mechanism",
                label="ws-ps",
            )
            _await(lambda: _dones(_events(client, "s1")) >= 1)
            kinds = [e["type"] for e in _events(client, "s1")]
            assert kinds[:2] == ["wake", "report"]
            assert "user" not in kinds
            live.finish("done", output="")
    finally:
        registry.close()


def test_opening_reads_the_table_before_looking_for_reports(registry, monkeypatch):
    """Reading the call table at open is what puts the note about a call
    whose lease lapsed while the server was down, and leaves no call
    running: the note found then is listened for all the same."""
    session = registry.open("s1")

    def read_table():
        session.inbox.put(
            "Call t1 (terminal: python train.py) was lost.",
            id="call-t1-lost",
            kind="mechanism",
            label="ws-ps",
        )
        return False

    session.calls_running = read_table
    scheduled = []
    monkeypatch.setattr(
        registry,
        "_loop",
        SimpleNamespace(call_soon_threadsafe=lambda fn, *args: scheduled.append(fn)),
    )
    registry._listen_for_reports(session)
    assert scheduled == [turns.watch_reports]


def test_what_an_edit_unsaid_stays_unsaid_across_a_restart(tmp_path, monkeypatch):
    """A call that ignores its stop for longer than the edit waits may
    outlive a restart. Its row says it was unsaid, so nontainer never
    reports it, lost or ended."""
    from nontainer_studio.dummy import DummyModel

    monkeypatch.setattr(sessions_mod, "UNSAY_WAIT", 0.1)

    def studio():
        return sessions_mod.Registry(
            model_factory=lambda spec=None: DummyModel(),
            store=tmp_path,
            default_model="dummy",
        )

    first = studio()
    session = first.open("s1")
    stuck = session.call_table.start(
        "web", "fetch https://example.com/slow", scope="turn-b", run="r2"
    )
    assert first.unsay_runs(session, ["r2"]) == [stuck.id]
    first.close()

    registry = studio()
    try:
        session = registry.open("s1")
        assert session.call_table.get(stuck.id).quiet
        assert session.reports() == []
    finally:
        registry.close()


def test_the_retention_sweep_takes_held_and_lost_calls_work(registry):
    """A held call's scratch session (its change no longer applied)
    holds work the agent was told about; once it has been idle for the
    delegate TTL the sweep deletes it. A running call's goes on."""
    session = registry.open("s1")
    store = registry._store
    table = session.call_table
    held = table.start("terminal", "make")
    store.scratch(f"s1@{session.ws.head}", "s1.call-aaaaaa").close()
    held.finish("held", output="conflict", error=True, held="s1.call-aaaaaa")
    running = table.start("terminal", "python train.py")

    assert registry.sweep() == []  # inside the TTL
    registry.delegate_ttl_hours = 1e-6
    time.sleep(0.01)
    assert registry.sweep() == ["s1.call-aaaaaa"]
    assert not store.exists("s1.call-aaaaaa")
    assert {c.id: c.state for c in table.calls()} == {
        held.id: "held",
        running.id: "running",
    }
    registry.delegate_ttl_hours = 0
    assert registry.sweep() == []  # 0 keeps everything
    running.finish("done")


def _png() -> bytes:
    """A 1x1 PNG."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
        + chunk(b"IEND", b"")
    )


class _Seeing:
    """An agno agent that keeps what each run opened with."""

    def __init__(self) -> None:
        self.runs: list[tuple[str, object]] = []

    async def arun(self, message, stream=True, stream_events=True, images=None):
        self.runs.append((message, images))
        yield SimpleNamespace(event="RunContent", content="seen it", run_id="run-1")
        yield SimpleNamespace(event="RunCompleted")


@pytest.mark.parametrize("vision", [True, False])
def test_a_woken_turn_sends_the_images_its_reports_carry(registry, vision):
    """A detached test_app call that ends while the session is idle
    reports with its captures, which the woken turn sends with its
    message to a model that sees images; one that doesn't is told they
    were left out."""
    from nontainer_studio.drivers import AgnoDriver

    registry.retitle = lambda session: None
    session = registry.open("s1")
    agent = _Seeing()
    session.driver = AgnoDriver(agent, session.inbox, "s1", vision=vision)
    session.inbox.put(
        "Call t2 (test_app: /) finished after 4 s. Its result:\n1 capture",
        kind="mechanism",
        label="ws-ps",
        images=[NoteImage(png=_png(), label="capture-1.png")],
    )
    session.turn_lock.acquire()
    asyncio.run(turns._run_turn(session, None, registry))

    ((message, images),) = agent.runs
    assert "1 capture" in message
    assert delegates.REPORTS_WAKE_MESSAGE in message
    if vision:
        (image,) = images
        assert image.content == _png()
    else:
        assert images is None
        assert "left out" in message


def test_reports_alone_wake_with_a_message_about_them():
    """A turn woken by reports alone says so, not that delegates
    answered."""
    assert "delegate answers above" in delegates.WAKE_MESSAGE
    assert "reports above" in delegates.REPORTS_WAKE_MESSAGE


def test_an_ask_sent_off_without_waiting_says_its_answer_wakes(registry, monkeypatch):
    """The studio's `sessions` tool goes through nontainer's dispatch with
    waking on: an ask that doesn't wait tells the agent to end its turn
    rather than poll."""
    session = registry.open("s1")
    seen = {}

    def fake_run_action(helper, action, **kwargs):
        seen.update(kwargs)
        return "delegated"

    monkeypatch.setattr("nontainer.sessions.run_action", fake_run_action)
    tool = registry._sessions_tool("s1", session.delegates)
    assert tool("ask", task="read it") == "delegated"
    assert seen["wakes"] is True


# A call that runs until something stops it, and stops at once when
# interrupted (a busy loop: an interrupt reaches python between steps).
UNTIL_STOPPED = (
    "!tool run_python "
    + json.dumps(
        {
            "code": "import time\nt = time.time()\n"
            "while time.time() - t < 60:\n    pass\nprint('ran out')"
        }
    )
    + "\n!text Started it."
)


def test_a_call_spoken_over_runs_in_the_background_until_stopped(scripted):
    """While its turn waits on it, a call is not in the background. Once
    the person speaks over it, it is, and a stop there kills it: it
    leaves the list, the agent hears that it was stopped, and a second
    stop finds it already ended."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    started = client.post("/api/sessions/s1/chat", json={"message": UNTIL_STOPPED})
    since = started.json()["since"]
    _await(lambda: any(c.running for c in session.call_table.calls()))
    assert client.get("/api/sessions/s1/background").json() == {"calls": []}

    client.post("/api/sessions/s1/chat", json={"message": "how is it going?"})
    _await(lambda: _dones(_events(client, "s1", since)) >= 1)
    (row,) = client.get("/api/sessions/s1/background").json()["calls"]
    assert row["tool"] == "run_python"
    assert row["summary"].startswith("import time")
    assert row["started"] <= time.time()

    stopped = client.post(f"/api/sessions/s1/background/{row['id']}/stop")
    assert stopped.status_code == 200
    _await(lambda: session.call_table.get(row["id"]).state == "killed")
    assert client.get("/api/sessions/s1/background").json() == {"calls": []}
    again = client.post(f"/api/sessions/s1/background/{row['id']}/stop")
    assert again.status_code == 409

    _await(lambda: any(e["type"] == "report" for e in _events(client, "s1", since)))
    (report,) = [e for e in _events(client, "s1", since) if e["type"] == "report"]
    assert "was stopped" in report["text"]


def test_only_a_call_in_the_background_is_stopped_there(registry):
    """A call its turn still waits on is the turn's stop's to end, and
    an unknown one is nobody's: both are refused, and neither is
    touched."""
    session = registry.open("s1")
    waited_on = session.call_table.start("terminal", "make", scope="turn-a", run="r1")
    with TestClient(server.build_app(registry)) as client:
        assert client.get("/api/sessions/s1/background").json() == {"calls": []}
        for call_id in (waited_on.id, "t99"):
            refused = client.post(f"/api/sessions/s1/background/{call_id}/stop")
            assert refused.status_code == 404
    assert not waited_on.killed


def test_a_background_stop_stops_its_fork_s_task_helpers(registry, monkeypatch):
    """The helpers a call's agent-defined tasks run are outside the
    sandbox a kill interrupts: a stop sees to those on the call's fork."""
    import agex

    session = registry.open("s1")
    live = session.call_table.start("run_python", "work()", fork="s1-t1")
    live.mark_detached()
    seen = []
    monkeypatch.setattr(turns, "tasks_enabled", lambda: True)
    monkeypatch.setattr(
        agex, "cancel_tasks", lambda ws, forks=(): seen.append((ws, set(forks)))
    )
    assert [c.id for c in session.background()] == [live.id]
    assert turns.stop_background(session, live.id) is True
    assert live.killed
    assert seen == [(session.ws, {"s1-t1"})]


@pytest.mark.skipif(
    not hasattr(Note, "passive"), reason="needs local passive inbox support"
)
def test_passive_session_note_never_starts_a_turn(registry):
    from nontainer_studio.drivers import AgnoDriver

    registry.retitle = lambda session: None
    session = registry.open("s1")
    agent = _Seeing()
    session.driver = AgnoDriver(agent, session.inbox, "s1")
    left = session.wakes_left
    note = session.inbox.put(
        "Calendar changed", label="session planner", kind="event", passive=True
    )
    assert not registry.may_wake(session)
    session.turn_lock.acquire()
    asyncio.run(turns._run_turn(session, None, registry))
    assert session.wakes_left == left and not agent.runs
    assert session.inbox.pending() == [note]
    session.turn_lock.acquire()
    asyncio.run(turns._run_turn(session, "check slots", registry))
    ((message, _),) = agent.runs
    assert (
        message.index("event from session planner")
        < message.index("Calendar changed")
        < message.index("check slots")
    )
    assert not session.inbox.pending()
