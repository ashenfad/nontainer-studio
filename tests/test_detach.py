"""Calls that come back early: each call the agent's tools run goes on a
fork of the session, a call the person speaks over comes back still
running so the agent can answer them, and how it ended reaches the
agent as a report that wakes the session if it is idle by then."""

import json
import time

import pytest
from nontainer.inbox import WAKE_HINT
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
    """The stop button ends what the turn set going: a call it started
    that still runs is killed, so nothing it changes lands. One an
    earlier turn started goes on."""
    session = registry.open("s1")
    table = session.call_table
    earlier = table.start("terminal", "python train.py")
    session.turn_started = time.time()
    time.sleep(0.01)
    this_turn = table.start("run_python", "import time; time.sleep(60)")
    assert turns._stop_calls(session) == [this_turn.id]
    assert this_turn.killed
    assert not earlier.killed
    for live in (earlier, this_turn):
        live.release()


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
