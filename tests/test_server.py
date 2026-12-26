"""Server plumbing — background turns + event-log transcript, session
lifecycle, preview/publish, time travel — exercised with a fake agent
(no LLM, no key)."""

import ast
import asyncio
import io
import json
import math
import re
import shutil
import sqlite3
import struct
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import loops
import pytest
import stuck
from nontainer import conversation
from nontainer.apps import render_test_app
from nontainer.apps import request as nt_request
from starlette.testclient import TestClient

from nontainer_studio import config, prompts, publishing, server, titles, turns
from nontainer_studio import session as session_mod
from nontainer_studio import sessions as sessions_mod
from nontainer_studio import skills as studio_skills
from nontainer_studio import summaries as summaries_mod
from nontainer_studio.config import AGENT_PYTHON_TIMEOUT

pytestmark = pytest.mark.usefixtures("loop")


class FakeAgent:
    """Yields a canned agno-shaped event stream."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def arun(self, message: str, stream: bool = True, stream_events: bool = True):
        self.seen.append(message)
        run_id = f"run-{len(self.seen)}"
        tool = SimpleNamespace(
            tool_name="terminal", tool_args={"command": "ls"}, run_id=run_id
        )
        yield SimpleNamespace(event="ToolCallStarted", tool=tool)
        yield SimpleNamespace(
            event="ToolCallCompleted",
            tool=SimpleNamespace(tool_name="terminal", result="a.txt"),
        )
        yield SimpleNamespace(event="RunContent", content="hello ", run_id=run_id)
        yield SimpleNamespace(event="RunContent", content="world")
        yield SimpleNamespace(event="RunCompleted")


def _fake(registry) -> None:
    """Fake the model behind ``registry``'s sessions on either loop:
    agno's agent is a ``FakeAgent``, agex's provider its stand-in."""
    registry._build_agent = lambda *a, **k: FakeAgent()
    registry._agex_model = lambda spec: loops.fake_provider()


def _drive_with(session, agent) -> None:
    """Swap the agno agent a live session's turns drive."""
    from nontainer_studio.drivers import AgnoDriver

    session.driver = AgnoDriver(agent, session.inbox, session.name)


class GatedAgent(FakeAgent):
    """A FakeAgent that holds its turn open until a gate is set —
    a delegate that is still running while the test looks at it."""

    def __init__(self, gate: threading.Event) -> None:
        super().__init__()
        self._gate = gate

    async def arun(self, message: str, stream: bool = True, stream_events: bool = True):
        while not self._gate.is_set():
            await asyncio.sleep(0.01)
        async for event in super().arun(
            message, stream=stream, stream_events=stream_events
        ):
            yield event


@pytest.fixture(autouse=True)
def knobs_off(monkeypatch):
    """Start with Studio's defaults even when the developer running the
    tests has enabled versioning, delegation or Commons locally."""
    monkeypatch.delenv("NONTAINER_STUDIO_COMMONS", raising=False)
    monkeypatch.delenv("NONTAINER_STUDIO_WSGIT", raising=False)
    monkeypatch.delenv("NONTAINER_STUDIO_SESSIONS", raising=False)


@pytest.fixture(autouse=True)
def dummy_on_agex(loop, monkeypatch):
    """The registries here name no model, or hand agno the dummy through
    their factory; on agex a session's model is resolved when it opens,
    so it is the dummy's provider there, unless a test fakes one."""
    if loop == "agex":
        from nontainer_studio.agex_dummy import DummyProvider

        monkeypatch.setattr(sessions_mod, "_agex_model", lambda spec: DummyProvider())


@pytest.fixture
def studio(tmp_path):
    """A real Registry over a tmp store, with the agent faked out —
    everything else (workspaces, dbs, forks, publish) is real."""
    registry = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(registry)
    with TestClient(server.build_app(registry)) as client:
        yield client, registry
    registry.close()


def test_schedules_list_hold_and_run_now(studio):
    client, registry = studio
    assert client.post("/api/sessions", json={"name": "plan"}).status_code == 200
    session = registry.get("plan")
    assert session.ws.files.exists("skills/scheduling/SKILL.md")
    session.ws.files.write(
        "cron/check.cron",
        "# home=plan since=2020-01-01T00:00:00Z\n@hourly echo ready > result.txt\n",
    )
    session.ws.files.write("cron/broken.cron", "@invalid echo broken\n")
    url = "/api/sessions/plan/schedules"
    rows = client.get(url).json()["schedules"]
    assert [row["path"] for row in rows] == [
        "/workspace/cron/broken.cron",
        "/workspace/cron/check.cron",
    ]
    assert [(row["name"], row["state"]) for row in rows] == [
        ("broken", "invalid"),
        ("check", "active"),
    ]
    assert client.post(f"{url}/check/pause").status_code == 200
    assert client.get(url).json()["schedules"][1]["hold"] == "paused in Studio"
    assert client.post(f"{url}/check/run").status_code == 409
    assert client.post(f"{url}/check/resume").status_code == 200
    assert client.post(f"{url}/check/run").json()["state"] == "ok"
    assert session.ws.files.read("result.txt") == b"ready\n"
    last = client.get(url).json()["schedules"][1]["last"]
    assert last["state"] == "ok"
    assert last["due"] <= last["started"] <= last["finished"] <= time.time()


def _seed_closed_schedule(registry, name, command):
    session = registry.open(name)
    due = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 2))
    session.ws.files.write(
        "cron/check.cron",
        f"# home={name} since=2020-01-01T00:00:00Z\n@at {due} {command}\n",
    )
    registry.release(name)


def _scheduled_events(registry, name, *, done=0):
    """Observe the transcript on disk without an HTTP request pinning the session."""
    deadline = time.monotonic() + 15
    path = registry._store.path / "events" / f"{name}.jsonl"
    while time.monotonic() < deadline:
        events = []
        if path.exists():
            try:
                events = [json.loads(line) for line in path.read_text().splitlines()]
            except json.JSONDecodeError:
                continue  # A writer is appending the last line.
        if (
            registry.schedule_registry.fires(name, "check")
            and sum(event["type"] == "done" for event in events) >= done
            and registry.get(name) is None
        ):
            return events
        time.sleep(0.02)
    pytest.fail(f"{name} did not settle and release: {events}")


@pytest.mark.parametrize("wake", [False, True], ids=["quiet", "woken"])
def test_closed_session_schedule_lands_and_releases(studio, wake):
    _, registry = studio
    command = "echo landed > report.txt"
    if wake:
        command += " && ws-wake 'Check the report'"
    _seed_closed_schedule(registry, "remind", command)
    assert registry.get("remind") is None

    events = _scheduled_events(registry, "remind", done=int(wake))
    assert [event["type"] for event in events].count("wake") == int(wake)
    if wake:
        assert any(
            event["type"] == "report" and "Check the report" in event["text"]
            for event in events
        )
    with registry._store.open("remind", create=False) as ws:
        assert ws.files.read("report.txt") == b"landed\n"
    assert registry.get("remind") is None


def test_closed_reader_includes_watch_on_a_scheduled_turn(studio, monkeypatch):
    _, registry = studio
    monkeypatch.setenv("NONTAINER_STUDIO_COMMONS", "on")
    memory = registry.open(".memory")
    memory.ws.files.write("shared/memory/ABOUT.md", "User preferences")
    memory.ws.files.write("shared/memory/MEMORY.md", "Dates in ISO format")
    memory.ws.commit()
    reader = registry.open("remind")
    assert reader.ws.terminal("ws-watch add /commons/memory/MEMORY.md")
    _seed_closed_schedule(registry, "remind", "ws-wake 'Check the report'")

    events = _scheduled_events(registry, "remind", done=1)
    assert sum(e["type"] == "wake" for e in events) == 1
    reports = [e["text"] for e in events if e["type"] == "report"]
    assert sum("Dates in ISO format" in text for text in reports) == 1
    assert any("Check the report" in text for text in reports)


def test_a_request_makes_a_clock_opened_session_resident(studio):
    client, registry = studio
    registry.open("remind")
    registry.release("remind")
    with registry.schedule_session("remind") as session:
        assert session.schedule_only
        assert not registry.release_schedule(session)
        assert (
            client.get("/api/sessions/remind/events?since=0&wait=0").status_code == 200
        )
    assert not registry.release_schedule(session)
    assert registry.get("remind") is session


@pytest.mark.parametrize("failures", [1, 3], ids=["recovers", "exhausted"])
def test_failed_scheduled_wake_retries_then_releases(tmp_path, monkeypatch, failures):
    from nontainer_studio import turns
    from nontainer_studio.dummy import DummyModel

    monkeypatch.setattr(turns, "SCHEDULE_RETRY_DELAYS", (0.15, 0.15))
    monkeypatch.setattr(turns, "RESUME_BACKOFFS", ())
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", "10")
    attempts = []

    async def reply(plan):
        if plan.offered and "Check the scheduled report" in plan.text:
            attempts.append((time.monotonic(), plan.text))
            if len(attempts) <= failures:
                raise RuntimeError("scripted wake failure")

    loops.patch_reply(monkeypatch, reply)
    registry = sessions_mod.Registry(
        model_factory=lambda *a: DummyModel(), store=tmp_path
    )
    with TestClient(server.build_app(registry)):
        _seed_closed_schedule(
            registry,
            "remind",
            "echo ran >> fired.txt && ws-wake 'Check the scheduled report'",
        )
        count = min(failures + 1, 3)
        events = _scheduled_events(registry, "remind", done=count)
        assert [event["type"] for event in events].count("wake") == count
        assert [event["type"] for event in events].count("error") == failures
        assert len(attempts) == count
        assert attempts[1][0] - attempts[0][0] >= 0.15
        assert "Re-delivered" in attempts[1][1]
        with registry._store.open("remind", create=False) as ws:
            assert ws.files.read("fired.txt") == b"ran\n"
            assert bool(ws.inbox().pending()) is (failures == 3)
            assert ws.inbox().delivered() == []
        if failures == 3:
            # Reopening the session must not refill the spent attempts
            # or resume automatic waking until the human speaks.
            session = registry.open("remind")
            assert session.wakes_left == 7
            assert not session.wake_ok


def _collect_until_done(client, session: str, since: int = 0) -> list[dict]:
    """Poll the transcript snapshot until a `done` event lands. (The
    SSE follow mode never ends, and TestClient drains responses — so
    tests use the ?wait=0 snapshot; the live follow path is exercised
    against a real uvicorn in the manual smoke.)"""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        data = client.get(f"/api/sessions/{session}/events?since={since}&wait=0")
        events = data.json()["events"]
        if any(e["type"] == "done" for e in events):
            return events
        time.sleep(0.02)
    stuck.report(f"{session}: no done event within 10s")
    raise AssertionError(f"no done event within 10s: {events}")


HANDLER = """
def get(req):
    return {"n": cache.get("n", 0)}

def post(req):
    cache["n"] = cache.get("n", 0) + 1
    return {"n": cache["n"]}
"""


def _seed_app(ws):
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write(
        "/workspace/app/index.html", b"<html><body><h1>counter</h1></body></html>"
    )
    ws.files.fs.write("/workspace/app/api/count.py", HANDLER.encode())
    ws.commit()


# -- chat: background turns + transcript --------------------------------------


def test_turn_runs_in_background_and_transcript_replays(studio):
    client, registry = studio
    assert client.post("/api/sessions", json={"name": "s1"}).status_code == 200

    r = client.post("/api/sessions/s1/chat", json={"message": "build me a thing"})
    assert r.status_code == 200 and r.json()["ok"]

    events = _collect_until_done(client, "s1")
    kinds = [e["type"] for e in events]
    # the poll snapshot sees the COMPACTED transcript: contiguous
    # delta runs merge at turn boundaries (live SSE streams granular)
    assert kinds == ["user", "tool_start", "tool_end", "text", "done"]
    assert events[0]["text"] == "build me a thing"
    # args ride STRUCTURED (the client renders tool calls per-type)
    started = next(e for e in events if e["type"] == "tool_start")
    assert started["args"] == {"command": "ls"}
    assert "".join(e["delta"] for e in events if e["type"] == "text") == "hello world"

    # a SECOND subscriber replays the identical transcript from 0 —
    # this is what makes session switching / reload safe
    replay = _collect_until_done(client, "s1")
    assert [e["type"] for e in replay] == kinds
    # and cursors let a client resume where it left off
    tail = _collect_until_done(client, "s1", since=events[-1]["seq"])
    assert [e["type"] for e in tail] == ["done"]


def test_every_event_carries_when_it_happened(studio):
    """The transcript reads durations off the events ("Thought for
    12s", "Worked for 3m"), so each carries a ts, in order; a merged
    delta run keeps its first chunk's."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions/s1/chat", json={"message": "go"})
    events = _collect_until_done(client, "s1")
    stamps = [e["ts"] for e in events]
    assert all(isinstance(t, float) for t in stamps), events
    assert stamps == sorted(stamps)
    assert abs(stamps[-1] - time.time()) < 60


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_native_thinking_streams_as_thinking_events(studio):
    """reasoning_content deltas on RunContent (and ReasoningContentDelta
    events) surface as `thinking` transcript events; mixed chunks split
    into thinking + text."""
    client, registry = studio

    class ThinkingAgent(FakeAgent):
        async def arun(self, message, stream=True, stream_events=True):
            self.seen.append(message)
            yield SimpleNamespace(
                event="RunContent", reasoning_content="hmm, ", run_id="run-1"
            )
            yield SimpleNamespace(
                event="ReasoningContentDelta", reasoning_content="let me see"
            )
            yield SimpleNamespace(
                event="RunContent", reasoning_content="… ok", content="the answer"
            )

    registry._build_agent = lambda *a, **k: ThinkingAgent()
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions/s1/chat", json={"message": "ponder"})
    events = _collect_until_done(client, "s1")
    kinds = [e["type"] for e in events]
    assert kinds == ["user", "thinking", "text", "done"]  # deltas compacted
    thought = "".join(e["delta"] for e in events if e["type"] == "thinking")
    assert thought == "hmm, let me see… ok"
    assert [e["delta"] for e in events if e["type"] == "text"] == ["the answer"]


def test_a_turn_warms_the_session_runtime(studio, monkeypatch):
    """The worker (or a dud guest) starts on the first execution, so a
    turn starts it on a worker thread, where the model call hides it.
    Opening a session starts nothing."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.open("s1")
    warmed = threading.Event()
    monkeypatch.setattr(session.ws.runtime, "warm", warmed.set)
    assert not warmed.is_set()

    client.post("/api/sessions/s1/chat", json={"message": "go"})
    _collect_until_done(client, "s1")
    assert warmed.wait(5)


def test_a_failed_warm_leaves_the_turn_alone(studio, monkeypatch):
    """Warming is best-effort: a guest that will not boot fails again,
    and is reported, at the first execution. The turn runs regardless."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.open("s1")
    tried = threading.Event()

    def refuse() -> None:
        tried.set()
        raise RuntimeError("no guest today")

    monkeypatch.setattr(session.ws.runtime, "warm", refuse)
    client.post("/api/sessions/s1/chat", json={"message": "go"})
    events = _collect_until_done(client, "s1")
    assert tried.wait(5)
    assert events[-1]["type"] == "done"
    assert not any(e["type"] == "error" for e in events)


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_artifact_events_harvest_from_tool_result_note(studio):
    """A tool result carrying a `[ui artifacts: ...]` note yields
    first-class `artifact` events, one per pair, positioned right after
    the `tool_end` — the note stays in the result text (model-facing),
    the events are additive and carry the render kind."""
    client, registry = studio

    class ArtifactAgent(FakeAgent):
        async def arun(self, message, stream=True, stream_events=True):
            self.seen.append(message)
            result = (
                "plotted 2 series\n"
                "[ui artifacts: trend -> /workspace/ui/trend.plotly.json, "
                "raw -> /workspace/ui/raw.table.json]"
            )
            yield SimpleNamespace(
                event="ToolCallCompleted",
                tool=SimpleNamespace(tool_name="run_python", result=result),
            )
            yield SimpleNamespace(event="RunContent", content="here you go")

    registry._build_agent = lambda *a, **k: ArtifactAgent()
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions/s1/chat", json={"message": "plot it"})
    events = _collect_until_done(client, "s1")

    kinds = [e["type"] for e in events]
    assert kinds == ["user", "tool_end", "artifact", "artifact", "text", "done"]
    arts = [e for e in events if e["type"] == "artifact"]
    assert arts[0] == {
        **arts[0],
        "name": "trend",
        "path": "/workspace/ui/trend.plotly.json",
        "kind": "plotly",
    }
    assert (
        arts[1]["path"] == "/workspace/ui/raw.table.json" and arts[1]["kind"] == "table"
    )
    # the note survives in the model-facing result text
    tool_end = next(e for e in events if e["type"] == "tool_end")
    assert "[ui artifacts:" in tool_end["result"]


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_artifact_event_survives_a_long_tool_result(studio):
    """The note rides at the tail of the result; parsing must use the
    RAW result, not the 2000-char-capped tool_end text, or a long
    result truncates the note (and the artifact) away."""
    client, registry = studio

    class LongResultAgent(FakeAgent):
        async def arun(self, message, stream=True, stream_events=True):
            self.seen.append(message)
            result = (
                "x" * 5_000 + "\n[ui artifacts: big -> /workspace/ui/big.plotly.json]"
            )
            yield SimpleNamespace(
                event="ToolCallCompleted",
                tool=SimpleNamespace(tool_name="run_python", result=result),
            )

    registry._build_agent = lambda *a, **k: LongResultAgent()
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions/s1/chat", json={"message": "go"})
    events = _collect_until_done(client, "s1")

    # the capped tool_end lost the note...
    tool_end = next(e for e in events if e["type"] == "tool_end")
    assert "[ui artifacts:" not in tool_end["result"]
    # ...but the artifact event survived (parsed from the raw result)
    art = next(e for e in events if e["type"] == "artifact")
    assert art["path"] == "/workspace/ui/big.plotly.json" and art["kind"] == "plotly"


def test_tool_result_without_note_emits_no_artifact_events(studio):
    """The common case: an ordinary tool result yields only tool_end."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions/s1/chat", json={"message": "list files"})
    events = _collect_until_done(client, "s1")
    assert not any(e["type"] == "artifact" for e in events)


def test_the_agno_driver_maps_tool_calls_with_their_id_and_failure():
    """A tool's start and end carry agno's call id, so the client pairs
    them when calls run in parallel; a call that raised ends with
    ``is_error``, and agno's ToolCallError after it adds nothing."""
    from agno.models.response import ToolExecution
    from agno.run.agent import RunEvent
    from nontainer.turns import RunStarted, ToolEnded, ToolStarted

    from nontainer_studio.drivers import _AgnoEvents

    events = _AgnoEvents()
    started = ToolExecution(
        tool_call_id="c1", tool_name="terminal", tool_args={"command": "ls"}
    )
    assert events.feed(
        SimpleNamespace(
            event=RunEvent.tool_call_started.value, tool=started, run_id="r1"
        )
    ) == [
        RunStarted(run_id="r1"),
        ToolStarted(call_id="c1", name="terminal", args={"command": "ls"}),
    ]
    failed = ToolExecution(
        tool_call_id="c1", tool_name="terminal", tool_call_error=True, result="boom"
    )
    assert events.feed(
        SimpleNamespace(event=RunEvent.tool_call_completed.value, tool=failed)
    ) == [ToolEnded(call_id="c1", name="terminal", result="boom", is_error=True)]
    assert (
        events.feed(
            SimpleNamespace(
                event=RunEvent.tool_call_error.value, tool=failed, error="boom"
            )
        )
        == []
    )


def test_tool_events_carry_the_call_id_and_whether_it_failed():
    """The transcript's tool events carry the call id (None where a loop
    gave none, so the client pairs by name) and whether it failed."""
    from nontainer.turns import ToolEnded, ToolStarted

    assert turns._client_events(
        ToolStarted(call_id="c1", name="terminal", args={"command": "ls"})
    ) == [
        {
            "type": "tool_start",
            "name": "terminal",
            "call_id": "c1",
            "args": {"command": "ls"},
        }
    ]
    assert turns._client_events(
        ToolEnded(call_id="c1", name="terminal", result="boom", is_error=True)
    ) == [
        {
            "type": "tool_end",
            "name": "terminal",
            "call_id": "c1",
            "is_error": True,
            "result": "boom",
        }
    ]
    (ended,) = turns._client_events(ToolEnded(call_id="", name="terminal"))
    assert ended["call_id"] is None and ended["is_error"] is False


def test_the_transcript_takes_events_from_any_thread_and_loop(studio):
    """A follower waiting on one loop sees what is published from a
    worker thread, and from a coroutine on another thread's own loop
    (a delegate's, when no server loop runs it)."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    since = session.next_seq

    async def follow(n: int) -> list[str]:
        got: list[str] = []
        async for _, event in session.follow(since):
            got.append(event["text"])
            if len(got) == n:
                return got
        return got

    async def main() -> list[str]:
        # each thread starts while the follower's loop is idle, waiting:
        # a wake that isn't thread-safe never reaches it
        following = asyncio.ensure_future(follow(1))
        await asyncio.sleep(0.05)
        worker = threading.Thread(
            target=session.publish, args=({"type": "notice", "text": "thread"},)
        )
        worker.start()
        got = await asyncio.wait_for(following, timeout=5)
        worker.join()
        following = asyncio.ensure_future(follow(2))
        await asyncio.sleep(0.05)
        other = threading.Thread(
            target=lambda: asyncio.run(
                session.emit({"type": "notice", "text": "other loop"})
            )
        )
        other.start()
        got = await asyncio.wait_for(following, timeout=5)
        other.join()
        return got

    assert asyncio.run(main()) == ["thread", "other loop"]


def test_starter_skills_are_mounted_read_only(studio):
    """A session is given the repo's starter skills as read-only mounts
    under /workspace/skills: listed and readable, but not its files. No
    write lands, nothing versions them (so no commit, delegate or fork
    carries a copy), and a skill the agent writes sits beside them as
    its own."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    files = client.get("/api/sessions/s1/files").json()["files"]
    assert "/workspace/skills/building-apps/SKILL.md" in files
    assert "/workspace/skills/building-apps/starters/dashboard/app/app.jsx" in files

    ws = registry.get("s1").ws
    with pytest.raises(PermissionError):
        ws.files.write("/workspace/skills/building-apps/SKILL.md", "agent-edited")
    assert not any(
        p.startswith("/workspace/skills/") for p in ws.provider.working_files()
    )
    assert not ws.uncommitted

    ws.files.write("/workspace/skills/mine/SKILL.md", "---\nname: mine\n---\n")
    assert "/workspace/skills/mine/SKILL.md" in ws.provider.working_files()


def test_the_seeded_skill_teaches_the_verbs_the_session_has(studio):
    """The debugging ladder names terminal verbs, and an agent sent to
    type one that is not there loses the step. `ws-curl` is the verb on
    every rung — plain `curl` is the real one, which reaches the network
    instead of the app — so the ladder teaches that spelling and no
    other, and the same holds for the two unit-test verbs it ends on.
    """
    client, registry = studio
    client.post("/api/sessions", json={"name": "sk"})
    session = registry.get("sk")
    text = session.ws.files.fs.read("/workspace/skills/building-apps/SKILL.md").decode()

    for verb in ("ws-curl", "ws-pytest", "ws-vitest"):
        assert verb in text
        assert verb in session.ws.runtime.commands
    # never the bare spelling as an instruction: `curl api/x` reaches
    # the network on a rung whose shell is real
    assert "`curl api/x`" not in text
    # markers are resolved away, never seeded raw
    assert "<!--if:" not in text and "<!--endif-->" not in text


def test_skill_conditionals_resolve_for_a_command_less_executor():
    """The other side of the gate, on the resolver directly: a dud-like
    executor gets the no-commands variant and is told WHY curl is
    absent (its presence on PATH is the trap)."""
    src = (
        "1. read the log\n"
        "<!--if:commands-->\n"
        "2. `curl api/x` in the terminal\n"
        "<!--endif-->\n"
        "<!--if:no-commands-->\n"
        "2. test_app — no `curl` builtin here\n"
        "<!--endif-->\n"
        "tail line\n"
    )
    with_cmds = sessions_mod.Registry._resolve_skill_text(src, commands=True)
    assert "curl api/x" in with_cmds
    assert "test_app" not in with_cmds

    without = sessions_mod.Registry._resolve_skill_text(src, commands=False)
    assert "curl api/x" not in without
    assert "test_app" in without

    for out in (with_cmds, without):
        assert "<!--if:" not in out and "<!--endif-->" not in out
        assert out.startswith("1. read the log\n")
        assert out.endswith("tail line\n")  # surrounding text survives


def test_skill_conditionals_resolve_on_delegation_too():
    """A `delegation` block is kept where the session can delegate and
    bring the work back, a `no-delegation` one where it cannot, and the
    executor's `commands` blocks resolve beside them."""
    src = (
        "top\n"
        "<!--if:delegation-->\n"
        "ask a delegate per scene\n"
        "<!--endif-->\n"
        "<!--if:no-delegation-->\n"
        "build every scene yourself\n"
        "<!--endif-->\n"
        "<!--if:commands-->\n"
        "termish\n"
        "<!--endif-->\n"
        "tail\n"
    )
    resolve = sessions_mod.Registry._resolve_skill_text
    both = resolve(src, commands=True, delegation=True)
    assert "ask a delegate" in both and "termish" in both
    assert "build every scene yourself" not in both
    neither = resolve(src, commands=False, delegation=False)
    assert "build every scene yourself" in neither
    assert "ask a delegate" not in neither and "termish" not in neither
    for out in (both, neither):
        assert "<!--" not in out
        assert out.startswith("top\n") and out.endswith("tail\n")


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_usage_events_reach_the_transcript(studio):
    """Per-call token usage rides a `usage` event for the UI."""
    client, registry = studio

    class MeteredAgent(FakeAgent):
        async def arun(self, message, stream=True, stream_events=True):
            self.seen.append(message)
            yield SimpleNamespace(
                event="ModelRequestCompleted",
                input_tokens=123_456,
                cache_read_tokens=100_000,
                run_id="run-1",
            )
            yield SimpleNamespace(event="RunContent", content="done")

    registry._build_agent = lambda *a, **k: MeteredAgent()
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions/s1/chat", json={"message": "go"})
    events = _collect_until_done(client, "s1")
    kinds = [e["type"] for e in events]
    assert kinds == ["user", "usage", "text", "done"]
    usage = next(e for e in events if e["type"] == "usage")
    assert usage["input_tokens"] == 123_456 and usage["cached_tokens"] == 100_000


def test_chat_missing_session_and_empty_message(studio):
    client, _ = studio
    assert (
        client.post("/api/sessions/nope/chat", json={"message": "x"}).status_code == 404
    )
    client.post("/api/sessions", json={"name": "s1"})
    assert (
        client.post("/api/sessions/s1/chat", json={"message": "  "}).status_code == 400
    )


def test_a_message_sent_while_busy_is_queued_not_refused(studio):
    """A turn already running no longer refuses the next message: it
    queues, for the agent to read with its next tool result. 202,
    because nothing has run yet — and the queue is on the SERVER, so a
    reload sees what is still waiting."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.turn_lock.acquire()  # simulate a running turn
    session.in_turn = True  # ... held by a turn, not by a publish
    try:
        r = client.post("/api/sessions/s1/chat", json={"message": "use a log scale"})
        assert r.status_code == 202
        note_id = r.json()["queued"]
        assert [n.text for n in session.inbox.pending()] == ["use a log scale"]

        info = client.get("/api/sessions/s1").json()
        assert info["busy"] is True
        assert info["queued"] == [{"id": note_id, "text": "use a log scale"}]

        # the rail's own row is unchanged: busy is busy
        assert client.get("/api/sessions").json()["sessions"] == [
            {
                "name": "s1",
                "title": "New session",
                "description": None,
                "busy": True,
                "model": None,
                "delegates": 0,
                "delegate_count": 0,
                "delegates_running": 0,
            }
        ]

        # withdrawn while it is still pending, and gone for good after
        assert client.delete(f"/api/sessions/s1/queue/{note_id}").status_code == 200
        assert session.inbox.pending() == []
        assert client.get("/api/sessions/s1").json()["queued"] == []
        assert client.delete(f"/api/sessions/s1/queue/{note_id}").status_code == 404
    finally:
        session.turn_lock.release()


def test_a_queued_message_outlives_a_restart(studio, tmp_path):
    """The queue is kept in the store, outside the session's branches:
    a message sent while a turn ran is still waiting after the server
    restarts, under the same id, for the rail to list and the next
    turn to read."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.turn_lock.acquire()  # simulate a running turn
    session.in_turn = True
    try:
        r = client.post("/api/sessions/s1/chat", json={"message": "use a log scale"})
        note_id = r.json()["queued"]
    finally:
        session.turn_lock.release()

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    try:
        waiting = reborn.open("s1").inbox.pending()
        assert [(n.id, n.text) for n in waiting] == [(note_id, "use a log scale")]
    finally:
        reborn.close()


def test_an_idle_session_runs_the_message_instead_of_queueing_it(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    r = client.post("/api/sessions/s1/chat", json={"message": "hello"})
    assert r.status_code == 200 and "queued" not in r.json()
    _collect_until_done(client, "s1")
    assert registry.get("s1").inbox.pending() == []


def test_bad_session_name_400(studio):
    client, _ = studio
    assert client.post("/api/sessions", json={"name": "../evil"}).status_code == 400


def test_index_serves_shell(studio):
    client, _ = studio
    r = client.get("/")
    assert r.status_code == 200 and "nontainer-studio" in r.text


# -- preview + publish ---------------------------------------------------------


def test_preview_dispatches_into_live_runtime(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)

    r = client.get("/preview/s1/")
    assert r.status_code == 200 and "counter" in r.text
    assert client.post("/preview/s1/api/count").json() == {"n": 1}
    assert client.get("/preview/s1/api/count").json() == {"n": 1}
    assert client.get("/preview/nope/").status_code == 404


def test_publish_freezes_a_snapshot(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    client.post("/preview/s1/api/count")  # live state: n=1

    pub = client.post("/api/sessions/s1/publish").json()
    assert pub["url"].startswith("/apps/") and pub["commit"]

    # the snapshot serves, read-only: GET works, VFS/cache mutation 500s
    assert "counter" in client.get(pub["url"]).text
    assert client.post(f"{pub['url']}api/count").status_code == 500
    # and it carries the app tree, not the session: the live `cache` the
    # preview has been writing is not in the published commit, so the
    # handler reads its own default rather than the conversation's state
    assert client.get(f"{pub['url']}api/count").json() == {"n": 0}
    assert client.get("/preview/s1/api/count").json() == {"n": 1}

    # the live session keeps moving; the published version doesn't
    session.ws.files.fs.write("/workspace/app/index.html", b"<h1>moved on</h1>")
    session.ws.commit()
    assert "moved on" in client.get("/preview/s1/").text
    assert "counter" in client.get(pub["url"]).text


NAMES_HANDLER = (
    b"def get(req):\n"
    b'    db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")\n'
    b"    return {'names': [r[0] for r in db.query('SELECT v FROM t')]}\n"
)


def _db_of(registry, name: str) -> str:
    """Where a session's db is: the manifest row says so, and nothing
    else may — a name never decides a path."""
    return registry._manifest()["sessions"][name]["db"]


def _app_db_of(registry, token: str) -> str:
    return registry._manifest()["apps"][token]["db"]


def _seed_db_app(session):
    """An app whose only content is a handler reading the app db."""
    session.ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    session.ws.files.fs.write("/workspace/app/api/names.py", NAMES_HANDLER)
    session.ws.commit()


def test_a_published_app_serves_over_the_sessions_live_db(studio):
    """`db` is a handle to an external store, and publishing is a
    deployment against that store rather than a snapshot of it: the
    app's row names the session's db, so the session's later writes
    are there for its users and its users' writes are there for the
    session."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_db_app(session)
    session.db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
    session.db.execute("INSERT INTO t VALUES ('at-publish')")

    pub = client.post("/api/sessions/s1/publish").json()
    assert pub["version"] == "v1" and pub["url"] == f"/apps/{pub['token']}/"
    assert client.get(f"{pub['url']}api/names").json() == {"names": ["at-publish"]}

    session.db.execute("INSERT INTO t VALUES ('after-publish')")
    assert client.get(f"{pub['url']}api/names").json() == {
        "names": ["at-publish", "after-publish"]
    }
    # the app names the session's db; nothing was copied anywhere
    assert _app_db_of(registry, pub["token"]) == _db_of(registry, "s1")
    assert not (registry._store.path / "dbs" / "apps").exists()


def test_a_second_version_serves_over_the_same_db(studio):
    """Versions are code; the store is one. A row written through the
    app between publishes is still there under v2 — and it is in the
    session's db, because that is the file the app serves over."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_db_app(session)
    pub = client.post("/api/sessions/s1/publish").json()
    assert client.get(f"{pub['url']}api/names").json() == {"names": []}

    session.db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
    session.db.execute("INSERT INTO t VALUES ('a user typed this')")

    session.ws.files.fs.write("/workspace/app/index.html", b"<h1>v2</h1>")
    session.ws.commit()
    v2 = client.post("/api/sessions/s1/publish", json={}).json()
    assert v2["token"] == pub["token"] and v2["version"] == "v2"

    # same URL, new code, the SAME db
    assert client.get(v2["url"]).text == "<h1>v2</h1>"
    assert client.get(f"{v2['url']}api/names").json() == {
        "names": ["a user typed this"]
    }


# -- apps: versions, the app's db, the registry ---------------------------------


def _store_tags(store) -> dict:
    """Every tag in the kvgit store, as kvgit stores it (scope prefixes
    included) — the only way to see what a publication really left
    behind in the scope that outlives its session."""
    from nontainer import Store

    st = Store(store)
    try:
        return dict(st.repo.tags.items())
    finally:
        st.close()


def _registry(store) -> dict:
    """nontainer's own publication registry, as the store reads it: each
    publication by name, with its current version and each version's ref
    by name — the table the studio's app entries are keyed against."""
    from nontainer import Store

    st = Store(store)
    try:
        return {
            name: {
                "current": pub.current,
                "versions": {v.version: {"ref": str(v.ref)} for v in pub.versions},
            }
            for name, pub in st.publications().items()
        }
    finally:
        st.close()


def _publish(client, session: str, **body) -> dict:
    r = client.post(f"/api/sessions/{session}/publish", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_web_reaches_the_agent_and_never_a_published_app(studio, monkeypatch):
    """`web` spends the operator's OpenRouter key, so an agent session
    gets it, with a timeout above a deep search, and a published
    snapshot, which serves anyone holding its link, does not. A fork is
    an agent session too."""

    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.delenv("NONTAINER_STUDIO_WEB", raising=False)
    monkeypatch.delenv("NONTAINER_STUDIO_MEDIA", raising=False)
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    config = session.ws.runtime.python_config
    assert "web" in config.host_objects
    assert config.timeout == AGENT_PYTHON_TIMEOUT
    # media writes into its own session's workspace, so each has its own
    assert config.host_objects["media"]._ws is session.ws
    fork = client.post("/api/sessions/s1/fork", json={}).json()
    child = registry.get(fork["name"])
    forked = child.ws.runtime.python_config
    assert "web" in forked.host_objects
    assert forked.host_objects["media"]._ws is child.ws
    # one connection pool for every session, and none left bound at close
    parent_media = config.host_objects["media"]
    child_media = forked.host_objects["media"]
    assert parent_media._client is child_media._client

    session.ws.files.fs.write("/workspace/app/index.html", b"<p>hi</p>")
    session.ws.commit()
    pub = _publish(client, "s1")
    served = registry.resolve(pub["token"]).runtime.python_config
    assert "web" not in served.host_objects
    assert "media" not in served.host_objects
    assert "db" in served.host_objects
    assert served.timeout == 30.0

    registry.close()
    registry._sessions.clear()
    assert parent_media._ws is None and child_media._ws is None


def test_without_web_the_agent_is_neither_given_nor_told_of_it(studio, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setenv("NONTAINER_STUDIO_WEB", "off")
    monkeypatch.setenv("NONTAINER_STUDIO_MEDIA", "off")
    assert prompts._python_primer() == prompts.DB_PRIMER
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    config = registry.get("s1").ws.runtime.python_config
    assert "web" not in config.host_objects
    assert "media" not in config.host_objects
    assert config.timeout == 30.0

    monkeypatch.delenv("NONTAINER_STUDIO_WEB")
    primer = prompts._python_primer()
    assert prompts.WEB_PRIMER in primer
    assert prompts.MEDIA_PRIMER not in primer
    monkeypatch.delenv("NONTAINER_STUDIO_MEDIA")
    assert prompts.MEDIA_PRIMER in prompts._python_primer()


def test_publish_makes_a_publication_and_marks_the_transcript(scripted, tmp_path):
    """A version is a version of a nontainer publication named for the
    app's token, the app's row names the session's db, and the
    conversation gets a landmark: the marker carries the SESSION commit
    and tree it was made at, so it can be come back to."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    _run(client, "s1", _script("/workspace/app/index.html", "<h1>one</h1>", "built it"))

    pub = _publish(client, "s1")
    token = pub["token"]
    record = _registry(tmp_path)[token]
    assert record["current"] == "v1"
    assert f"@store/{token}/v1" in _store_tags(tmp_path)
    # the studio's half of the table: token -> publication name, route, db
    entry = registry._manifest()["apps"][token]
    assert entry["pub"] == token
    assert entry["db"] == _db_of(registry, "s1")
    assert entry["versions"]["v1"]["ref"] == record["versions"]["v1"]["ref"]

    events = client.get("/api/sessions/s1/events?wait=0").json()["events"]
    marker = next(e for e in events if e["type"] == "publish")
    assert marker["token"] == token
    assert marker["version"] == "v1"
    assert marker["url"] == f"/apps/{token}/"
    assert marker["head"] == pub["commit"] == registry.get("s1").ws.head
    assert marker["tree"] == pub["tree"]


def test_a_version_carries_the_app_and_not_the_session(studio):
    """What a capability URL hands out is the `app/` tree and the rows
    that describe it — not the notes, the uploads, the skills or the
    conversation record sitting elsewhere in the session. A handler
    under a published version can read its whole tree, and an export
    hands over that whole tree, so "the whole tree" had better be the
    app."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.ws.files.write("/workspace/private-notes.md", "do not ship this")
    _seed_app(session.ws)
    pub = _publish(client, "s1")

    served = registry.resolve(pub["token"])
    seen = served.files.list("/workspace", recursive=True)
    assert "/workspace/app/index.html" in seen
    assert not any("private-notes" in p or "/skills/" in p for p in seen)
    # the session still holds all of it — the version is a derived
    # commit, not a narrowing of the branch
    assert "/workspace/private-notes.md" in session.ws.files.list(
        "/workspace", recursive=True
    )


def test_shared_backend_code_lives_under_app(studio, tmp_path):
    """Everything a published app RUNS from lives under `app/`. A
    version is that tree, so a module at the workspace root imports
    fine in the live preview and raises on every request once
    published — the trap this asserts nobody falls into.

    `_`-prefixed files under `app/api/` are where it goes: the api/
    prefix routes only to a bare handler name (no slash, no leading
    underscore) and static serving refuses everything under api/, so
    the module is importable and reachable by nobody, exactly as
    handler source is. Asserted through a published app after a cold
    restart, and asserted of the SKILL too, because what the agent is
    told is the half that decides where the module ends up.
    """
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    fs = session.ws.files.fs
    fs.makedirs("/workspace/app/api", exist_ok=True)
    fs.makedirs("/workspace/helpers", exist_ok=True)
    fs.write("/workspace/helpers/outside.py", b"def fn():\n    return 'outside'\n")
    fs.write("/workspace/app/api/_shared.py", b"def fn():\n    return 'shared'\n")
    fs.write(
        "/workspace/app/api/under.py",
        b"def get(req):\n    from app.api._shared import fn\n    return {'v': fn()}\n",
    )
    fs.write(
        "/workspace/app/api/outside.py",
        b"def get(req):\n    from helpers.outside import fn\n    return {'v': fn()}\n",
    )
    fs.write("/workspace/app/index.html", b"<h1>hi</h1>")
    session.ws.commit()
    # against the live workspace both import, which is why the wrong
    # one is so easy to write
    assert client.get("/preview/s1/api/under").json() == {"v": "shared"}
    assert client.get("/preview/s1/api/outside").json() == {"v": "outside"}
    pub = _publish(client, "s1")

    # cold: a fresh registry over the same store, nothing cached
    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    try:
        with TestClient(server.build_app(reborn)) as client2:
            assert client2.get(f"{pub['url']}api/under").json() == {"v": "shared"}
            assert client2.get(f"{pub['url']}api/outside").status_code == 500
            # ...and the module is not a download
            assert client2.get(f"{pub['url']}api/_shared.py").status_code == 404
            assert client2.get(f"{pub['url']}api/_shared").status_code == 404
    finally:
        reborn.close()

    skill = _app_guide()
    assert "app/api/_shared.py" in skill
    assert "from app.api._shared import fn" in skill
    assert "/helpers/<mod>.py" not in skill


def test_a_served_version_is_frozen_code_over_a_live_db(studio):
    """The split the whole model rests on. A handler's write to the
    workspace never lands and is refused loudly — the cache and the
    filesystem alike, under process isolation too, where the worker
    refuses a write to a read-only filesystem at open rather than
    losing it at a garbage-collected close. The app db is the other
    half: writes there work, which is the point of the app owning one.
    """
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    session.ws.files.fs.write(
        "/workspace/app/api/note.py",
        b"def post(req):\n"
        b"    open('/workspace/app/scribble.txt', 'w').write('nope')\n"
        b"    return {'ok': True}\n",
    )
    session.ws.files.fs.write(
        "/workspace/app/api/counter.py",
        b"def post(req):\n    cache['n'] = 1\n    return {'ok': True}\n",
    )
    session.ws.files.fs.write(
        "/workspace/app/api/tally.py",
        NAMES_HANDLER + b"\n\n"
        b"def post(req):\n"
        b'    db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")\n'
        b"    db.execute(\"INSERT INTO t VALUES ('from the app')\")\n"
        b"    return {'ok': True}\n",
    )
    session.ws.commit()
    pub = _publish(client, "s1")

    assert client.post(f"{pub['url']}api/counter").status_code == 500
    assert client.post(f"{pub['url']}api/note").status_code == 500
    assert client.get(f"{pub['url']}scribble.txt").status_code == 404
    snapshot = registry.resolve(pub["token"])
    assert snapshot.frozen
    assert not snapshot.files.fs.exists("/workspace/app/scribble.txt")

    assert client.post(f"{pub['url']}api/tally").json() == {"ok": True}
    assert client.get(f"{pub['url']}api/tally").json() == {"names": ["from the app"]}
    # and it landed in the store the session holds: the app's write is
    # a write to the live db, which is the point of one
    assert session.db.query("SELECT v FROM t") == [("from the app",)]


def test_a_published_app_is_readable_from_a_sandboxed_iframe(studio):
    """The preview iframe has no allow-same-origin, so it is an opaque
    origin and everything a published app fetches from it — the jsx
    loader's app.jsx, the app's own api calls — is cross-origin. Static
    files, handler responses and preflights all have to say so, or the
    app works in a tab and fails in the pane."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    session.ws.files.fs.write("/workspace/app/app.jsx", b"export default 1\n")
    session.ws.commit()
    pub = _publish(client, "s1")

    for path in ("", "app.jsx", "api/count"):
        r = client.get(f"{pub['url']}{path}")
        assert r.status_code == 200, path
        assert r.headers["access-control-allow-origin"] == "*", path

    # a JSON POST from app code preflights first
    pre = client.options(
        f"{pub['url']}api/count",
        headers={
            "origin": "null",
            "access-control-request-method": "POST",
            "access-control-request-headers": "content-type",
        },
    )
    assert pre.status_code == 204
    assert pre.headers["access-control-allow-origin"] == "*"
    assert "POST" in pre.headers["access-control-allow-methods"]
    assert pre.headers["access-control-allow-headers"] == "content-type"
    # and the answer to the real request carries the header too
    assert (
        client.post(f"{pub['url']}api/count").headers["access-control-allow-origin"]
        == "*"
    )
    # an unknown token is still a 404, with the header (the iframe has
    # to be able to READ that answer to report it)
    missing = client.get("/apps/not-a-real-token/")
    assert missing.status_code == 404
    assert missing.headers["access-control-allow-origin"] == "*"


def test_make_current_repoints_the_url(studio, tmp_path):
    """The URL belongs to the app. Rolling back is a pointer move — no
    republish, no new token, the same link in someone's inbox.

    Two pointers have to agree on where it lands: the manifest row the
    studio serves from, and nontainer's own registry, which decides
    which version `unpublish` refuses to drop."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    session.ws.files.fs.write("/workspace/app/index.html", b"<h1>one</h1>")
    session.ws.commit()
    pub = _publish(client, "s1")
    session.ws.files.fs.write("/workspace/app/index.html", b"<h1>two</h1>")
    session.ws.commit()
    v2 = _publish(client, "s1")
    assert client.get(pub["url"]).text == "<h1>two</h1>"
    assert _registry(tmp_path)[pub["token"]]["current"] == "v2"

    app = client.post(
        f"/api/apps/{pub['token']}/current", json={"version": "v1"}
    ).json()
    assert app["current"] == "v1"
    assert client.get(pub["url"]).text == "<h1>one</h1>"
    assert _registry(tmp_path)[pub["token"]]["current"] == "v1"
    # and forward again
    client.post(f"/api/apps/{pub['token']}/current", json={"version": "v2"})
    assert client.get(v2["url"]).text == "<h1>two</h1>"
    assert (
        client.post(
            f"/api/apps/{pub['token']}/current", json={"version": "v9"}
        ).status_code
        == 400
    )


def test_unpublish_removes_the_publication_and_manifest(studio, tmp_path):
    """Taking the app down drops its row, and with it the app's claim
    on the db. The FILE is not unpublish's to remove — the session
    that made it is still writing there — and no verb but the sweep
    ever removes one."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    session.db.execute("CREATE TABLE t (v TEXT)")
    pub = _publish(client, "s1")
    _publish(client, "s1", name="release")
    token = pub["token"]
    assert client.get(pub["url"]).status_code == 200

    assert client.delete(f"/api/apps/{token}").json() == {"ok": True}

    assert client.get(pub["url"]).status_code == 404
    # both versions go, the current one last, and the record with them
    assert token not in _registry(tmp_path)
    assert not any(t.startswith(f"@store/{token}/") for t in _store_tags(tmp_path))
    assert client.get("/api/apps").json()["apps"] == []
    assert client.delete(f"/api/apps/{token}").status_code == 404
    # the session's store is untouched, and still named by its row
    assert (tmp_path / _db_of(registry, "s1")).exists()
    session.db.execute("INSERT INTO t VALUES ('still here')")
    assert session.db.query("SELECT v FROM t") == [("still here",)]


def test_delete_version_refuses_the_current_and_the_last(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    pub = _publish(client, "s1")
    token = pub["token"]
    # the only version, and the current one
    assert client.delete(f"/api/apps/{token}/versions/v1").status_code == 400

    _publish(client, "s1")  # v2, now current
    assert client.delete(f"/api/apps/{token}/versions/v2").status_code == 400
    app = client.delete(f"/api/apps/{token}/versions/v1").json()
    assert [v["name"] for v in app["versions"]] == ["v2"]
    assert client.get(pub["url"]).status_code == 200
    assert client.delete(f"/api/apps/{token}/versions/v1").status_code == 400


def _origin_of(client, token: str, version: str) -> str | None:
    """The origin tag the app's row records for one version."""
    app = next(a for a in client.get("/api/apps").json()["apps"] if a["token"] == token)
    return next(v["origin"] for v in app["versions"] if v["name"] == version)


def _drop_origin(registry, token: str, version: str) -> None:
    """Rewrite a version's row without its origin field — the shape of
    a row written before publishing named the commit."""
    manifest = registry._manifest()
    manifest["apps"][token]["versions"][version].pop("origin", None)
    registry._save_manifest(manifest)


def test_publishing_names_the_origin_commit(studio, tmp_path):
    """A version's `app/` tree is the app; the ORIGIN is the whole
    session at that publish. The studio names that commit store-scoped
    so it has a token an agent can spell, and so the history behind it
    is pinned for as long as the version is."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)

    pub = _publish(client, "s1")
    token = pub["token"]
    assert pub["origin"] == f"{token}/v1/origin"
    assert _origin_of(client, token, "v1") == pub["origin"]
    # the name is on the commit the row records, not on the derived one
    assert _store_tags(tmp_path)[f"@store/{pub['origin']}"] == pub["commit"]

    # and a second version gets one of its own
    registry.get("s1").ws.files.fs.write("/workspace/app/index.html", b"<h1>two</h1>")
    registry.get("s1").ws.commit()
    v2 = _publish(client, "s1")
    assert v2["origin"] == f"{token}/v2/origin" and v2["commit"] != pub["commit"]
    assert _store_tags(tmp_path)[f"@store/{v2['origin']}"] == v2["commit"]


def test_deleting_a_version_releases_its_origin_tag(studio, tmp_path):
    """The tag is a GC root over the origin session's history. The
    version it was kept for going is what releases it — nontainer's
    unpublish removes only what its own publish wrote."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    pub = _publish(client, "s1")
    v2 = _publish(client, "s1")
    token = pub["token"]

    assert client.delete(f"/api/apps/{token}/versions/v1").status_code == 200
    tags = _store_tags(tmp_path)
    assert f"@store/{pub['origin']}" not in tags
    assert f"@store/{v2['origin']}" in tags  # the version that stayed kept its


# -- descriptions: what an app is, for whoever meets it later ----------------


@pytest.fixture
def describing(tmp_path, monkeypatch):
    """The `studio` fixture with the description generator armed — a
    registry that HAS a model, and a stand-in where the model call at
    publish time would be."""
    generator = Scripted(default="Describes")
    monkeypatch.setattr(summaries_mod, "generate_description", generator)
    registry = sessions_mod.Registry(
        model_factory=lambda *a: None, store=tmp_path, default_model="dummy"
    )
    _fake(registry)
    with TestClient(server.build_app(registry)) as client:
        yield client, registry, generator
    registry.close()


def _app_row(client, token: str) -> dict:
    return next(
        a for a in client.get("/api/apps").json()["apps"] if a["token"] == token
    )


def test_publishing_describes_the_app(describing):
    """A URL and a title say what an app is called. What it IS comes off
    the conversation that built it, which is the thing a human scanning
    their apps — or an agent weighing its origin tag — does not have."""
    client, registry, generator = describing
    client.post("/api/sessions", json={"name": "s1"})
    _turn(client, "s1", "build me a revenue dashboard")
    _seed_app(registry.get("s1").ws)

    token = _publish(client, "s1")["token"]
    assert _app_row(client, token)["description"] == "Describes 1"
    # read off the session's transcript, on the session's own model
    spec, transcript = generator.calls[0]
    assert spec == "dummy" and "build me a revenue dashboard" in transcript

    # it rides the APP, not the version: publishing again describes the
    # app as it now stands
    _publish(client, "s1")
    assert _app_row(client, token)["description"] == "Describes 2"
    versions = _app_row(client, token)["versions"]
    assert len(versions) == 2 and not any("description" in v for v in versions)


def test_a_description_that_fails_is_not_a_failed_publish(describing):
    """An app that publishes is worth more than a sentence about it."""
    client, registry, generator = describing
    generator.answers = [RuntimeError("no provider")]
    client.post("/api/sessions", json={"name": "s1"})
    _turn(client, "s1", "build me a thing")
    _seed_app(registry.get("s1").ws)

    token = _publish(client, "s1")["token"]
    assert _app_row(client, token)["description"] == ""

    # and the next publish, which answers, fills the tier that was left
    _publish(client, "s1")
    assert _app_row(client, token)["description"] == "Describes 2"


def test_the_humans_description_outranks_the_generated_one(describing):
    """The same two tiers a title has: what a person wrote about their
    own app wins, and the generated one stays underneath."""
    client, registry, generator = describing
    client.post("/api/sessions", json={"name": "s1"})
    _turn(client, "s1", "build me a thing")
    _seed_app(registry.get("s1").ws)
    token = _publish(client, "s1")["token"]

    r = client.post(
        f"/api/apps/{token}/description", json={"description": "  Our  team's  board "}
    )
    assert r.status_code == 200 and r.json()["description"] == "Our team's board"
    assert _app_row(client, token)["description"] == "Our team's board"

    # a later publish still writes the tier underneath...
    _publish(client, "s1")
    assert _app_row(client, token)["description"] == "Our team's board"
    # ...and clearing theirs reveals it
    cleared = client.post(f"/api/apps/{token}/description", json={"description": ""})
    assert cleared.json()["description"] == "Describes 2"

    assert (
        client.post("/api/apps/nosuchtoken/description", json={"description": "x"})
    ).status_code == 404


def test_an_app_published_from_a_wordless_session_has_no_description(describing):
    """Nothing said, nothing to say about it — and no empty sentence
    stored where the human's own words go."""
    client, registry, generator = describing
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)

    token = _publish(client, "s1")["token"]
    assert _app_row(client, token)["description"] == ""
    assert generator.calls == []  # an empty transcript asks no model


def test_nothing_is_described_without_a_model(studio):
    """The same rule titles run under: a registry with no model
    configured generates nothing."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _turn(client, "s1", "build me a thing")
    _seed_app(registry.get("s1").ws)

    token = _publish(client, "s1")["token"]
    assert _app_row(client, token)["description"] == ""


def test_unpublishing_releases_every_origin_tag(studio, tmp_path):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    pub = _publish(client, "s1")
    v2 = _publish(client, "s1")

    assert client.delete(f"/api/apps/{pub['token']}").json() == {"ok": True}
    tags = _store_tags(tmp_path)
    assert f"@store/{pub['origin']}" not in tags
    assert f"@store/{v2['origin']}" not in tags


def test_a_version_row_with_no_origin_is_read_and_deleted_as_it_is(studio, tmp_path):
    """A version whose commit was never named has no origin, and every
    reader says so rather than reconstructing one: the app lists with
    none, and removing it drops the row and looks for no tag."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    pub = _publish(client, "s1")
    v2 = _publish(client, "s1")
    token = pub["token"]
    _drop_origin(registry, token, "v1")

    assert _origin_of(client, token, "v1") is None
    assert client.delete(f"/api/apps/{token}/versions/v1").status_code == 200
    assert [
        v["name"] for v in client.get("/api/apps").json()["apps"][0]["versions"]
    ] == ["v2"]
    # the row went; the name nothing recorded is still on the store,
    # which is what makes it safe to leave rows like this alone
    assert f"@store/{v2['origin']}" in _store_tags(tmp_path)


def test_deleting_the_origin_session_leaves_the_app_served(studio, tmp_path):
    """The publication promise: a store-scoped tag outlives the branch
    that made it, and the app's row still names the db — so the URL
    keeps working, and keeps WRITING, after the conversation behind it
    is gone."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_db_app(session)
    session.ws.files.fs.write(
        "/workspace/app/api/add.py",
        b"def post(req):\n"
        b'    db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")\n'
        b"    db.execute(\"INSERT INTO t VALUES ('after the session went')\")\n"
        b"    return {'ok': True}\n",
    )
    session.ws.commit()
    session.db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
    session.db.execute("INSERT INTO t VALUES ('published')")
    pub = _publish(client, "s1")

    assert client.delete("/api/sessions/s1").json() == {"ok": True}
    assert client.get("/api/sessions").json()["sessions"] == []

    # cold path too: nothing cached, no session to reopen
    registry._published.clear()
    assert client.post(f"{pub['url']}api/add").json() == {"ok": True}
    assert client.get(f"{pub['url']}api/names").json() == {
        "names": ["published", "after the session went"]
    }
    assert client.get("/api/apps").json()["apps"][0]["session"] == "s1"


def test_one_app_per_session_and_version_names(studio):
    """Every publish is a new version of the session's one app; a name
    may be given, and must be a name a tag can carry and one this app
    doesn't already hold.

    The name rules are the store's — it raises the kind of error a
    caller's mistake gets, so the refusal reaches the client as a 400
    and not as a fault."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)

    first = _publish(client, "s1")
    again = _publish(client, "s1")
    assert again["token"] == first["token"] and again["version"] == "v2"

    named = _publish(client, "s1", name="release-1")
    assert named["token"] == first["token"] and named["version"] == "release-1"

    # The default name counts the app's versions rather than its vN's,
    # so a named version pushes the next number along rather than being
    # overwritten by it.
    assert _publish(client, "s1")["version"] == "v4"
    assert len(client.get("/api/apps").json()["apps"]) == 1

    for bad in ("", "a/b", "a%b", "release-1"):
        r = client.post("/api/sessions/s1/publish", json={"name": bad})
        assert r.status_code == 400, bad


def test_a_version_whose_record_fails_is_taken_back_down(studio, tmp_path):
    """A published version with no manifest row is a URL nothing can
    reach and a branch nothing will ever collect. Taking it back down
    is a plain removal and never a pointer move: a version after the
    first lands with `current=False` and the URL moves to it only once
    the row naming it is on disk, so the version being removed is one
    nothing was pointing at."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    pub = _publish(client, "s1")
    token = pub["token"]

    def boom(*a, **k):
        raise RuntimeError("the record could not be written")

    moves = []
    original = publishing._head_tree
    set_current = registry._store.set_current
    registry._store.set_current = lambda *a: moves.append(a) or set_current(*a)
    publishing._head_tree = boom
    try:
        session.ws.files.write("/workspace/app/index.html", "<h1>v2</h1>")
        with pytest.raises(RuntimeError):
            registry.publish("s1")
    finally:
        publishing._head_tree = original
        registry._store.set_current = set_current

    assert moves == []  # nothing to move back, so nothing moved
    record = _registry(tmp_path)[token]
    assert sorted(record["versions"]) == ["v1"] and record["current"] == "v1"
    app = client.get("/api/apps").json()["apps"][0]
    assert [v["name"] for v in app["versions"]] == ["v1"]
    assert client.get(pub["url"]).status_code == 200
    # and the name is free again, because nothing of it was left behind
    assert _publish(client, "s1")["version"] == "v2"


def _publish_v2_leaving_the_pointer_behind(client, registry, session) -> dict:
    """Two versions, with the store's pointer stuck on the first: what
    a `set_current` that raised after the manifest row landed leaves
    behind. Returns the app, as the publish route says it."""
    session.ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    session.ws.files.fs.write("/workspace/app/index.html", b"<h1>one</h1>")
    session.ws.commit()
    pub = _publish(client, session.name)
    session.ws.files.fs.write("/workspace/app/index.html", b"<h1>two</h1>")
    session.ws.commit()

    def refuse(*a):
        raise RuntimeError("the pointer would not move")

    original = registry._store.set_current
    registry._store.set_current = refuse
    try:
        assert _publish(client, session.name)["version"] == "v2"
    finally:
        registry._store.set_current = original
    return pub


def test_a_publish_outlives_a_pointer_the_store_would_not_move(studio, tmp_path):
    """Which version an app serves is the MANIFEST's answer, and the
    store's pointer follows it.

    The row lands first and the store is pointed at it after, so a
    `set_current` that raises — or a machine that goes away in the
    window — leaves a version that is published, recorded and served
    while the store still names the one before it. Failing the request
    there would report a publish that happened as one that did not,
    and a retry would collide with the version already recorded. So it
    is logged, and the next registry to open the store reconciles the
    pointer with the manifest."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    pub = _publish_v2_leaving_the_pointer_behind(client, registry, session)
    token = pub["token"]

    # the publish stands: recorded, and serving off the new version
    app = client.get("/api/apps").json()["apps"][0]
    assert app["current"] == "v2"
    assert [v["name"] for v in app["versions"]] == ["v1", "v2"]
    assert client.get(pub["url"]).text == "<h1>two</h1>"
    assert _registry(tmp_path)[token]["current"] == "v1"  # the store is behind

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    try:
        assert _registry(tmp_path)[token]["current"] == "v2"
        # ...which is what lets v1 go: the store refuses to drop the
        # version it points at while others remain
        assert [v["name"] for v in reborn.delete_version(token, "v1")["versions"]] == [
            "v2"
        ]
        assert sorted(_registry(tmp_path)[token]["versions"]) == ["v2"]
    finally:
        reborn.close()


def test_taking_an_app_down_reconciles_the_pointer_first(studio, tmp_path):
    """`unpublish` removes an app's versions in an order the MANIFEST
    decides — the served one last, since the store refuses to drop the
    version it points at while others remain. A pointer left behind an
    earlier publish would make that order the wrong one and strand the
    version it names, so the pointer is reconciled before the first
    removal rather than at the next restart."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    token = _publish_v2_leaving_the_pointer_behind(client, registry, session)["token"]
    assert _registry(tmp_path)[token]["current"] == "v1"

    assert client.delete(f"/api/apps/{token}").json() == {"ok": True}
    # nothing of the app is left on the store, in either version
    assert token not in _registry(tmp_path)
    assert not any(t.startswith(f"@store/{token}/") for t in _store_tags(tmp_path))


def test_a_manifest_naming_a_version_the_store_lost_is_left_alone(
    studio, tmp_path, caplog
):
    """Reconciling moves the store's pointer to the version the
    manifest names. When the store does not hold that version at all,
    the manifest is the half that is wrong and no pointer move fixes
    it, so it is logged and left: a row a human can still read beats a
    guess written over it."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    pub = _publish(client, "s1")
    token = pub["token"]
    manifest = registry._manifest()
    manifest["apps"][token]["current"] = "v9"
    registry._save_manifest(manifest)

    with caplog.at_level("WARNING", logger="nontainer_studio.publishing"):
        reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
        _fake(reborn)
        try:
            assert reborn._manifest()["apps"][token]["current"] == "v9"
            assert _registry(tmp_path)[token]["current"] == "v1"
        finally:
            reborn.close()
    assert any("v9" in m for m in caplog.messages)


def test_publishing_a_session_with_no_app_is_refused(studio):
    """A version IS the `app/` tree, so a session that has not built one
    has no version to make — and the refusal is the caller's to fix,
    not a server fault."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    registry.get("s1").ws.files.write("/workspace/notes.md", "thinking about it")

    r = client.post("/api/sessions/s1/publish")
    assert r.status_code == 400
    assert "no files under 'app/'" in r.json()["error"]
    assert client.get("/api/apps").json()["apps"] == []


def test_publish_refuses_a_turn_in_flight(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    session.turn_lock.acquire()
    try:
        assert client.post("/api/sessions/s1/publish").status_code == 409
    finally:
        session.turn_lock.release()


def test_the_marker_lands_under_the_same_reservation_as_the_tag(scripted):
    """The publish route holds ONE reservation across the tag and the
    marker. A chat request that won the turn lock in between would put
    its `user` event above a landmark whose commit predates it — and
    restoring to that marker would then rewind the files out from under
    a prompt still on screen. So a chat racing a publish is refused,
    and the marker is always the last event of the two."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    _run(client, "s1", _script("/workspace/app/index.html", "one", "built it"))
    session = registry.get("s1")

    # the reservation is real: a chat arriving mid-publish is refused
    assert session.turn_lock.acquire(blocking=False)
    try:
        assert (
            client.post(
                "/api/sessions/s1/chat", json={"message": "!text hi"}
            ).status_code
            == 409
        )
    finally:
        session.turn_lock.release()

    _publish(client, "s1")
    _run(client, "s1", "!text and now this")
    events = client.get("/api/sessions/s1/events?wait=0").json()["events"]
    marker = next(e for e in events if e["type"] == "publish")
    users = [e["seq"] for e in events if e["type"] == "user"]
    # the marker sits between the turn it names and the one after it
    assert [u < marker["seq"] for u in users] == [True, False]
    assert marker["head"] == next(
        e["head"] for e in events if e["type"] == "done" and e["seq"] < marker["seq"]
    )


def test_a_deleted_sessions_name_stays_with_its_app(studio, monkeypatch):
    """An app row names the session that published it, and a session
    opened under that name after the deletion would extend the dead
    session's app — over a URL somebody holds, on that app's database.
    So the name is the app's while the app is published: not minted,
    not accepted, and handed back by unpublishing."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    mine = _publish(client, "s1")
    assert client.delete("/api/sessions/s1").status_code == 200

    r = client.post("/api/sessions", json={"name": "s1"})
    assert r.status_code == 409 and "unpublish" in r.json()["error"]
    assert "s1" not in registry.known()

    # the mint draws the reserved name first and passes it over
    draws = iter(["s1", "fresh-otter"])
    monkeypatch.setattr(sessions_mod.petname, "Generate", lambda *a, **k: next(draws))
    assert client.post("/api/sessions", json={}).json()["name"] == "fresh-otter"

    # the app itself is untouched by any of this
    apps = client.get("/api/apps").json()["apps"]
    assert [(a["token"], a["session"]) for a in apps] == [(mine["token"], "s1")]

    assert client.delete(f"/api/apps/{mine['token']}").status_code == 200
    r = client.post("/api/sessions", json={"name": "s1"})
    assert r.status_code == 200 and r.json()["name"] == "s1"
    assert client.get("/api/apps").json()["apps"] == []


def test_choosing_which_app_to_publish_into_is_refused(studio):
    """A session publishes one app and nothing picks a lineage, so a
    body still carrying `app` is refused rather than published
    somewhere the caller did not mean. A fork gets an app of its own:
    the entry names the session that created it, and a version landed
    from another branch would leave the marker, the dirty count and
    branch-from-version all reading a session the files never came
    from."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    mine = _publish(client, "s1")

    for asked in ("new", mine["token"], "not-a-token"):
        r = client.post("/api/sessions/s1/publish", json={"app": asked})
        assert r.status_code == 400, asked
        assert "one app" in r.json()["error"]
    # ...and nothing was tagged or recorded on the way to refusing
    apps = client.get("/api/apps").json()["apps"]
    assert [(a["token"], [v["name"] for v in a["versions"]]) for a in apps] == [
        (mine["token"], ["v1"])
    ]

    fork = client.post("/api/sessions/s1/fork", json={}).json()["name"]
    theirs = _publish(client, fork)
    assert theirs["token"] != mine["token"] and theirs["version"] == "v1"
    owners = {a["token"]: a["session"] for a in client.get("/api/apps").json()["apps"]}
    assert owners == {mine["token"]: "s1", theirs["token"]: fork}


def test_changed_since_answers_content_and_writes_apart(studio):
    """Two questions, two answers. Editing an app file changes the
    content; editing a note outside <root>/app leaves the app identical
    but still moves the tree — kvgit stamps every write with its own
    time, so `up_to_date` is the write question and `count` the content
    one."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    pub = _publish(client, "s1")

    def status() -> dict:
        apps = client.get("/api/sessions/s1/apps").json()["apps"]
        assert [a["token"] for a in apps] == [pub["token"]]
        return apps[0]["changed_since"]

    clean = {
        "since": "v1",
        "count": 0,
        "paths": [],
        "files": [],
        "up_to_date": True,
    }
    assert status() == clean

    session.ws.files.write("/workspace/notes.md", "not an app file")
    fresh = status()
    assert fresh["count"] == 0 and fresh["paths"] == []
    assert fresh["up_to_date"] is False  # written to, same app

    session.ws.files.write("/workspace/app/index.html", "<h1>changed</h1>")
    changed = status()
    assert changed["count"] == 1
    assert changed["paths"] == ["/workspace/app/index.html"]
    assert changed["up_to_date"] is False

    # publishing again closes both gaps
    _publish(client, "s1")
    assert status() == {**clean, "since": "v2"}


def test_changed_since_ignores_what_a_publish_leaves_out(studio):
    """app/logs/ and app/screenshots/ are the authoring loop's: a
    publish never carries them, so a request logged or a page captured
    is not an unpublished change. Counting them would show every
    ws-curl and test_app run as app work waiting to be saved. The
    exclusion is by directory, so a file whose name merely starts with
    `logs` still counts."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    _publish(client, "s1")

    def status() -> dict:
        return client.get("/api/sessions/s1/apps").json()["apps"][0]["changed_since"]

    fs = session.ws.files.fs
    fs.makedirs("/workspace/app/logs", exist_ok=True)
    fs.makedirs("/workspace/app/screenshots", exist_ok=True)
    fs.write("/workspace/app/logs/api.log", b"GET /api/x -> 200\n")
    fs.write("/workspace/app/screenshots/shot-1.png", b"\x89PNG")
    session.ws.commit()
    quiet = status()
    assert (quiet["count"], quiet["paths"], quiet["files"]) == (0, [], [])

    session.ws.files.write("/workspace/app/logsheet.html", "<h1>mine</h1>")
    counted = status()
    assert counted["paths"] == ["/workspace/app/logsheet.html"]
    assert [f["path"] for f in counted["files"]] == counted["paths"]


def _change(client, session: str, token: str, path: str, **params):
    return client.get(
        f"/api/sessions/{session}/apps/{token}/changes/file",
        params={"path": path, **params},
    )


def test_changed_since_measures_from_the_newest_version(studio):
    """Unsaved work is distance from the LAST SAVE, and the last save
    is the newest version — never whichever one the URL happens to
    serve. A session rolled back to v1 and left alone reads clean; the
    link being behind is the version list's news, not the count's."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    pub = _publish(client, "s1")
    for text in ("<h1>two</h1>", "<h1>three</h1>"):
        session.ws.files.write("/workspace/app/index.html", text)
        _publish(client, "s1")

    def status() -> dict:
        return client.get("/api/sessions/s1/apps").json()["apps"][0]["changed_since"]

    client.post(f"/api/apps/{pub['token']}/current", json={"version": "v1"})
    rolled_back = status()
    assert rolled_back["since"] == "v3"
    assert (rolled_back["count"], rolled_back["paths"]) == (0, [])
    assert rolled_back["up_to_date"] is True

    session.ws.files.write("/workspace/app/index.html", "<h1>unsaved</h1>")
    edited = status()
    assert edited["since"] == "v3"
    assert edited["files"] == [
        {
            "path": "/workspace/app/index.html",
            "status": "modified",
            "size": len("<h1>unsaved</h1>"),
        }
    ]


def test_the_changes_row_says_what_each_path_is(studio):
    """A path in the count is a file a human is about to look at, so
    the row carries what happened to it and how big it is: the live
    size for a file that is there, the published one for a file the
    session deleted."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    session.ws.files.write("/workspace/app/gone.txt", "bye")
    _publish(client, "s1")

    session.ws.files.write("/workspace/app/index.html", "<h1>edited</h1>")
    session.ws.files.write("/workspace/app/new.css", "body{}")
    session.ws.files.fs.remove("/workspace/app/gone.txt")
    session.ws.commit()

    row = client.get("/api/sessions/s1/apps").json()["apps"][0]["changed_since"]
    assert row["files"] == [
        {"path": "/workspace/app/gone.txt", "status": "removed", "size": 3},
        {
            "path": "/workspace/app/index.html",
            "status": "modified",
            "size": len("<h1>edited</h1>"),
        },
        {"path": "/workspace/app/new.css", "status": "added", "size": 6},
    ]
    # the paths list is the same paths in the same order, because the
    # count and the rows are one answer
    assert row["paths"] == [f["path"] for f in row["files"]]


def test_changes_file_answers_both_sides_of_one_path(studio):
    """The old side comes out of the published version, the new side
    out of the live workspace, and the status is recomputed from the
    two of them."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    session.ws.files.write("/workspace/app/gone.txt", "bye")
    pub = _publish(client, "s1")
    token = pub["token"]

    session.ws.files.write("/workspace/app/index.html", "<h1>edited</h1>")
    session.ws.files.write("/workspace/app/new.css", "body{}")
    session.ws.files.fs.remove("/workspace/app/gone.txt")
    session.ws.commit()

    modified = _change(client, "s1", token, "/workspace/app/index.html").json()
    assert modified == {
        "path": "/workspace/app/index.html",
        "since": "v1",
        "status": "modified",
        "old": "<html><body><h1>counter</h1></body></html>",
        "new": "<h1>edited</h1>",
        "size": len("<h1>edited</h1>"),
        "binary": False,
    }
    added = _change(client, "s1", token, "/workspace/app/new.css").json()
    assert (added["status"], added["old"], added["new"]) == ("added", None, "body{}")
    removed = _change(client, "s1", token, "/workspace/app/gone.txt").json()
    assert (removed["status"], removed["old"], removed["new"]) == (
        "removed",
        "bye",
        None,
    )
    assert removed["size"] == 3

    # the status is the two sides as they are NOW: put the bytes back
    # and the row that was expanded as modified answers unchanged
    session.ws.files.write(
        "/workspace/app/index.html", "<html><body><h1>counter</h1></body></html>"
    )
    session.ws.commit()
    assert (
        _change(client, "s1", token, "/workspace/app/index.html").json()["status"]
        == "unchanged"
    )


def test_changes_file_reads_the_version_it_is_asked_for(studio):
    """`since` is a parameter, so "what changed since v1" and "v3
    against v2" are the same read as "what have I not published"."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    pub = _publish(client, "s1")
    token = pub["token"]
    for text in ("<h1>two</h1>", "<h1>three</h1>"):
        session.ws.files.write("/workspace/app/index.html", text)
        _publish(client, "s1")

    path = "/workspace/app/index.html"
    newest = _change(client, "s1", token, path).json()
    assert newest["since"] == "v3" and newest["status"] == "unchanged"
    assert newest["old"] == newest["new"] == "<h1>three</h1>"

    since_v1 = _change(client, "s1", token, path, since="v1").json()
    assert since_v1["since"] == "v1" and since_v1["status"] == "modified"
    assert since_v1["old"] == "<html><body><h1>counter</h1></body></html>"
    assert since_v1["new"] == "<h1>three</h1>"


def test_changes_file_refuses_what_it_cannot_answer_for(studio):
    """A version the app does not hold is the caller's mistake (400).
    A file outside the published tree, and an app this session did not
    publish, are both "no such thing here" (404) — the endpoint reads
    one session's own app and nobody else's."""
    client, registry = studio
    for name in ("s1", "s2"):
        client.post("/api/sessions", json={"name": name})
        _seed_app(registry.get(name).ws)
    mine = _publish(client, "s1")["token"]
    theirs = _publish(client, "s2")["token"]

    path = "/workspace/app/index.html"
    assert _change(client, "s1", mine, path, since="v9").status_code == 400
    assert _change(client, "s1", mine, "/workspace/notes.md").status_code == 404
    assert _change(client, "s1", mine, "/workspace/app/../notes.md").status_code == 404
    assert _change(client, "s1", mine, "/workspace/app/never.txt").status_code == 404
    assert _change(client, "s1", theirs, path).status_code == 404
    assert _change(client, "s1", "nosuchtoken", path).status_code == 404


def test_changes_file_shows_sizes_where_it_cannot_show_bytes(studio, monkeypatch):
    """Two kinds of file a diff pane cannot render: one that is not
    text, and one too big to be read on screen. Both come back with
    their size and no bodies, so the caller offers the file instead of
    a diff — and the big one is never read at all, since the cap is
    decided on its size and a read of it would cost the server the
    whole blob for an answer that leaves it out."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_app(session.ws)
    parquet = b"PAR1\x00\x00\x00\x01" + bytes(range(256)) * 4
    session.ws.files.fs.write("/workspace/app/rows.parquet", parquet)
    big = ("x" * 79 + "\n") * 1000
    assert len(big.encode()) > publishing.CHANGE_BODY_MAX
    session.ws.files.write("/workspace/app/big.txt", big)
    token = _publish(client, "s1")["token"]

    session.ws.files.fs.write("/workspace/app/rows.parquet", parquet + b"\x00more")
    session.ws.files.write("/workspace/app/big.txt", big + "one more line\n")
    session.ws.commit()

    binary = _change(client, "s1", token, "/workspace/app/rows.parquet").json()
    assert binary["binary"] is True and binary["status"] == "modified"
    assert binary["old"] is None and binary["new"] is None
    assert binary["size"] == len(parquet) + 5

    # guarded at the class every workspace filesystem is built on, so
    # the published side is covered as well as the live one
    from monkeyfs.virtual import VirtualFS

    unguarded = VirtualFS.read

    def read(self, path):
        assert path != "/workspace/app/big.txt", "a side past the cap was read"
        return unguarded(self, path)

    monkeypatch.setattr(VirtualFS, "read", read)
    over_cap = _change(client, "s1", token, "/workspace/app/big.txt").json()
    assert over_cap["binary"] is True and over_cap["status"] == "modified"
    assert over_cap["old"] is None and over_cap["new"] is None
    assert over_cap["size"] == len(big.encode()) + len("one more line\n")


def test_reading_an_old_side_boots_no_executor(tmp_path, monkeypatch):
    """A diff is a branch read. Opening the published version to get
    the old bytes passes no execution settings, so the studio's
    selected backend is never asked for one — on a rung where an
    executor is a machine, expanding a row would otherwise boot a VM
    per file."""
    from nontainer.executor import LocalExecutor

    built: list[str] = []

    def factory():
        built.append("executor")
        return LocalExecutor()

    monkeypatch.setattr(config, "_executor_factory", lambda: factory)
    registry = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    try:
        session = registry.create()
        _seed_app(session.ws)
        token = registry.publish(session.name)["token"]
        session.ws.files.write("/workspace/app/index.html", "<h1>edited</h1>")
        built.clear()

        change = registry.app_file_change(session, token, "/workspace/app/index.html")

        assert change["old"] == "<html><body><h1>counter</h1></body></html>"
        assert change["new"] == "<h1>edited</h1>"
        assert built == []
    finally:
        registry.close()


def test_a_delegate_may_read_a_change_and_still_not_publish(studio):
    """The changes view is a read, and a delegate's readonly view keeps
    it: a human looking at what the delegate built needs to see the
    edit. Publishing is the verb that stays the parent's."""
    client, registry = studio
    registry.open("boss")
    child = registry.open_delegate("boss", "boss.scout")
    _seed_app(child.ws)
    token = registry.publish(child.name)["token"]
    child.ws.files.write("/workspace/app/index.html", "<h1>the delegate's</h1>")
    child.ws.commit()

    change = _change(client, child.name, token, "/workspace/app/index.html")
    assert change.status_code == 200
    assert change.json()["new"] == "<h1>the delegate's</h1>"
    assert client.post(f"/api/sessions/{child.name}/publish").status_code == 409


def test_apps_registry_lists_every_app(studio):
    client, registry = studio
    for name in ("s1", "s2"):
        client.post("/api/sessions", json={"name": name})
        _seed_app(registry.get(name).ws)
    client.post("/api/sessions/s1/title", json={"title": "Dashboard"})
    a = _publish(client, "s1")
    b = _publish(client, "s2")

    apps = client.get("/api/apps").json()["apps"]
    assert {row["token"] for row in apps} == {a["token"], b["token"]}
    mine = next(row for row in apps if row["token"] == a["token"])
    assert mine["session"] == "s1"
    assert mine["title"] == "Dashboard"
    assert mine["current"] == "v1"
    assert mine["url"] == a["url"]
    assert [v["name"] for v in mine["versions"]] == ["v1"]
    # the per-session view filters, and adds the live comparison
    rows = client.get("/api/sessions/s2/apps").json()["apps"]
    assert [row["token"] for row in rows] == [b["token"]]
    assert "changed_since" in rows[0]


def test_old_shape_publications_migrate_on_load(studio, tmp_path, caplog):
    """The anchor-branch shape: a token naming a forked branch, served
    over the session's live db. On load each becomes an app with a v1
    naming that same db, and the anchor branch goes; an entry whose
    branch is gone is dropped rather than left 404ing."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_db_app(session)
    session.db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
    session.db.execute("INSERT INTO t VALUES ('shared')")
    branch = "s1-pub-deadbeef"
    snapshot = session.ws.fork(branch)
    checkpoint = snapshot.head
    snapshot.close()
    manifest = registry._manifest()
    manifest["published"] = {
        "live-token": {"branch": branch, "session": "s1", "checkpoint": checkpoint},
        "dead-token": {"branch": "s1-pub-gone", "session": "s1", "checkpoint": "beef"},
    }
    registry._save_manifest(manifest)

    with caplog.at_level("INFO", logger="nontainer_studio.publishing"):
        reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    try:
        with TestClient(server.build_app(reborn)) as client2:
            apps = client2.get("/api/apps").json()["apps"]
            assert [row["token"] for row in apps] == ["live-token"]
            assert apps[0]["current"] == "v1"
            # the same live db it was served over before, named
            # rather than copied
            r = client2.get("/apps/live-token/api/names")
            assert r.json() == {"names": ["shared"]}
            assert _app_db_of(reborn, "live-token") == _db_of(reborn, "s1")
        assert reborn._manifest()["published"] == {}
        assert _registry(tmp_path)["live-token"]["current"] == "v1"
    finally:
        reborn.close()
    text = "\n".join(caplog.messages)
    assert "migrated live-token" in text and "dropped dead-token" in text


def test_a_manifest_in_the_old_shape_is_filled_in_and_serves(studio, tmp_path):
    """Where a db is used to be its session's NAME, so an old install
    holds `dbs/<name>.sqlite` for every session and a copy at
    `dbs/apps/<token>.sqlite` for every app. Opening the registry
    writes those paths down as rows — nothing moves, no copy is
    merged — and after that one fill there is a single shape: every
    row names its file, and a name never decides a path again."""
    client, registry = studio
    for name in ("s1", "s1.helper"):
        client.post("/api/sessions", json={"name": name})
    session = registry.get("s1")
    _seed_db_app(session)
    session.db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
    session.db.execute("INSERT INTO t VALUES ('in the copy')")
    token = _publish(client, "s1")["token"]

    # rewrite the install into the shape that predates db ids: files
    # named for their sessions, an app holding a copy of its own, and
    # a manifest that records none of it
    manifest = registry._manifest()
    for name in ("s1", "s1.helper"):
        shutil.copyfile(
            tmp_path / _db_of(registry, name), tmp_path / "dbs" / f"{name}.sqlite"
        )
    copy = tmp_path / "dbs" / "apps" / f"{token}.sqlite"
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(tmp_path / _db_of(registry, "s1"), copy)
    for name in ("s1", "s1.helper"):
        (tmp_path / _db_of(registry, name)).unlink()
    manifest["sessions"] = ["s1", "s1.helper"]  # the bare-list shape
    manifest["apps"][token]["db"] = f"dbs/apps/{token}.sqlite"
    manifest["delegates"]["s1.helper"] = "s1"
    registry._save_manifest(manifest)
    registry.close()

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    try:
        rows = reborn._manifest()["sessions"]
        assert rows["s1"]["db"] == "dbs/s1.sqlite"
        assert rows["s1.helper"]["db"] == "dbs/s1.helper.sqlite"
        assert _app_db_of(reborn, token) == f"dbs/apps/{token}.sqlite"

        with TestClient(server.build_app(reborn)) as client2:
            url = f"/apps/{token}/"
            assert client2.get(f"{url}api/names").json() == {"names": ["in the copy"]}
            # the copy is the app's own db, and the session's is its
            # own: a copy already made is a fact, and merging its rows
            # into anything is not the studio's to do
            live = reborn.open("s1")
            live.db.execute("INSERT INTO t VALUES ('after the fill')")
            assert client2.get(f"{url}api/names").json() == {"names": ["in the copy"]}
            assert live.db.query("SELECT v FROM t") == [
                ("in the copy",),
                ("after the fill",),
            ]

            # deletes as before: the rows go, the files stay for the
            # sweep, and the app's copy is nobody's to take
            assert client2.delete("/api/sessions/s1").json() == {"ok": True}
            assert client2.get("/api/sessions").json()["sessions"] == []
            assert client2.get(f"{url}api/names").json() == {"names": ["in the copy"]}
    finally:
        reborn.close()


def _tagged_app(registry, session, token, versions, current=None) -> dict:
    """The layout a version had before publications, built by hand: one
    store-scoped `pub/<token>/<version>` tag per version, a manifest row
    naming it, and the app's db copied beside the session's."""
    rows = {}
    for i, (version, html) in enumerate(versions):
        session.ws.files.write("/workspace/app/index.html", html)
        session.ws.commit()
        tag = f"pub/{token}/{version}"
        commit = registry._store.tags.add(
            session.ws,
            tag,
            info={
                "token": token,
                "session": session.name,
                "version": version,
                "title": "Old app",
            },
        )
        rows[version] = {
            "tag": tag,
            "commit": commit,
            "tree": publishing._head_tree(session.ws),
            "created": 100.0 + i,
        }
    db = registry._store.path / "dbs" / "apps" / f"{token}.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(registry._store.path / _db_of(registry, session.name), db)
    manifest = registry._manifest()
    entry = {
        "token": token,
        "session": session.name,
        "title": "Old app",
        "created": 100.0,
        "db": f"dbs/apps/{token}.sqlite",
        "current": current or versions[-1][0],
        "versions": rows,
    }
    manifest["apps"][token] = entry
    registry._save_manifest(manifest)
    return entry


def test_tagged_versions_migrate_to_publications(studio, tmp_path, caplog):
    """The one-way migration. Each recorded tag is published again as a
    version of a publication named for the token — same names, same
    order, same pointer — and the tag goes. A version whose origin
    session was deleted comes across too: the tag is still there, and
    that is what the state is re-derived from."""
    client, registry = studio
    for name in ("s1", "s2"):
        client.post("/api/sessions", json={"name": name})
    live = _tagged_app(
        registry,
        registry.get("s1"),
        "live-app",
        [("v1", "<h1>one</h1>"), ("v2", "<h1>two</h1>")],
        current="v1",  # the URL was rolled back
    )
    _tagged_app(registry, registry.get("s2"), "orphan-app", [("v1", "<h1>alone</h1>")])
    assert client.delete("/api/sessions/s2").json() == {"ok": True}

    with caplog.at_level("INFO", logger="nontainer_studio.publishing"):
        reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    try:
        record = _registry(tmp_path)
        assert sorted(record["live-app"]["versions"]) == ["v1", "v2"]
        assert record["live-app"]["current"] == "v1"  # the pointer came across
        assert sorted(record["orphan-app"]["versions"]) == ["v1"]
        # the old tags are gone, and the rows name publications now
        tags = _store_tags(tmp_path)
        assert not any(t.startswith("@store/pub/live-app/") for t in tags)
        assert not any(t.startswith("@store/pub/orphan-app/") for t in tags)
        entry = reborn._manifest()["apps"]["live-app"]
        assert entry["pub"] == "live-app"
        assert all("tag" not in v and v["ref"] for v in entry["versions"].values())
        # what the SESSION commit was is kept: it is what a marker
        # restores to and what changed_since measures against
        assert {v: r["commit"] for v, r in entry["versions"].items()} == {
            v: r["commit"] for v, r in live["versions"].items()
        }

        with TestClient(server.build_app(reborn)) as client2:
            assert "<h1>one</h1>" in client2.get("/apps/live-app/").text
            assert "<h1>alone</h1>" in client2.get("/apps/orphan-app/").text
            # and the pointer still moves
            client2.post("/api/apps/live-app/current", json={"version": "v2"})
            assert "<h1>two</h1>" in client2.get("/apps/live-app/").text
    finally:
        reborn.close()
    assert "migrated live-app" in "\n".join(caplog.messages)


def test_the_migration_resumes_after_a_crash(studio, tmp_path):
    """The window between a version landing on the store and the row
    naming it landing in the manifest. A crash in there must be
    recoverable, so the legacy tag — the only thing that could
    re-derive the version — outlives the manifest write rather than
    going with the publish, and the retry ADOPTS the version already
    published under that name instead of colliding with it."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _tagged_app(
        registry,
        registry.get("s1"),
        "crash-app",
        [("v1", "<h1>one</h1>"), ("v2", "<h1>two</h1>")],
        current="v1",
    )

    original = sessions_mod.Registry._save_manifest

    def die_once(self, manifest):
        app = manifest["apps"].get("crash-app") or {}
        if app.get("pub"):  # the row that names the publication
            raise RuntimeError("the machine went away mid-migration")
        return original(self, manifest)

    sessions_mod.Registry._save_manifest = die_once
    try:
        with pytest.raises(RuntimeError):
            sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    finally:
        sessions_mod.Registry._save_manifest = original

    # the versions are on the store and the manifest never heard: the
    # tags have to still be there, or nothing can finish the job
    assert sorted(_registry(tmp_path)["crash-app"]["versions"]) == ["v1", "v2"]
    crashed = _store_tags(tmp_path)
    assert "@store/pub/crash-app/v1" in crashed
    assert "@store/pub/crash-app/v2" in crashed

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    try:
        entry = reborn._manifest()["apps"]["crash-app"]
        record = _registry(tmp_path)["crash-app"]
        # once each, not twice, and pointing where it pointed
        assert sorted(entry["versions"]) == sorted(record["versions"]) == ["v1", "v2"]
        assert entry["current"] == record["current"] == "v1"
        # and only NOW do the tags go
        assert not any(
            t.startswith("@store/pub/crash-app/") for t in _store_tags(tmp_path)
        )
        with TestClient(server.build_app(reborn)) as client2:
            assert "<h1>one</h1>" in client2.get("/apps/crash-app/").text
    finally:
        reborn.close()


def test_the_migration_runs_once(studio, tmp_path):
    """Versions never move, so a second open has nothing to do: the
    refs it finds are the refs the first one wrote, and no version is
    published twice."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _tagged_app(registry, registry.get("s1"), "once-app", [("v1", "<h1>one</h1>")])

    first = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    refs = first._manifest()["apps"]["once-app"]["versions"]
    first.close()
    second = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    try:
        assert second._manifest()["apps"]["once-app"]["versions"] == refs
        assert sorted(_registry(tmp_path)["once-app"]["versions"]) == ["v1"]
    finally:
        second.close()


def test_a_store_in_the_old_disk_format_moves_as_the_studio_opens_it(tmp_path, caplog):
    """A store nontainer 0.16 or earlier wrote keeps its kvgit data in
    diskcache's layout, which the current kvgit refuses. The studio
    moves it as it opens the store: the session and its files come
    through, the old files stay beside the new database, and the log
    says how to remove them."""
    diskcache = pytest.importorskip("diskcache")
    from kvgit.kv.disk import Disk

    made = tmp_path / "made"
    first = sessions_mod.Registry(model_factory=lambda *a: None, store=made)
    try:
        session = first.open("s1")
        session.ws.files.fs.write("/workspace/notes.md", b"hello\n")
        session.ws.commit()
    finally:
        first.close()

    # The same store in the old layout: the studio's files as they are,
    # and every kvgit key copied into diskcache.
    old = tmp_path / "old"
    shutil.copytree(
        made, old, ignore=lambda d, names: ["kvgit"] if Path(d) == made else []
    )
    source = Disk(str(made / "kvgit"))
    cache = diskcache.Cache(str(old / "kvgit"))
    for key, value in source.items():
        cache[key] = value
    cache.close()
    source.close()

    with caplog.at_level("WARNING", logger="nontainer_studio.sessions"):
        reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=old)
    try:
        assert "s1" in reborn.known()
        session = reborn.open("s1")
        assert session.ws.files.fs.read("/workspace/notes.md") == b"hello\n"
        assert (old / "kvgit" / "kvgit.sqlite3").is_file()
        assert (old / "kvgit" / "cache.db").is_file()
        assert "--remove-old" in caplog.text
    finally:
        reborn.close()


def test_restore_to_a_publish_rewinds_files_and_conversation(scripted):
    """A publish marker is an anchor like a user message is: restoring
    to one puts the files AND the agent's memory back where that version
    was tagged, and cuts the transcript after the marker — the marker
    itself survives, because the version it names still does."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    _run(client, "s1", _script("/workspace/app/index.html", "one", "made one"))
    pub = _publish(client, "s1")
    events = client.get("/api/sessions/s1/events?wait=0").json()["events"]
    marker = next(e for e in events if e["type"] == "publish")
    _run(client, "s1", _script("/workspace/app/index.html", "two", "made two"))
    session = registry.get("s1")
    assert session.ws.files.fs.read("/workspace/app/index.html") == b"two"
    assert len(_run_ids(registry, "s1")) == 2

    r = client.post("/api/sessions/s1/restore", json={"seq": marker["seq"]})
    assert r.status_code == 200, r.text

    assert session.ws.files.fs.read("/workspace/app/index.html") == b"one"
    assert len(_run_ids(registry, "s1")) == 1  # the second turn was unsaid
    after = client.get("/api/sessions/s1/events?wait=0").json()["events"]
    cut = next(e for e in after if e["type"] == "truncate")
    assert cut["to"] == marker["seq"] + 1
    visible = [e for _, e in sessions_mod.Registry._visible(session.events)]
    assert visible[-1]["type"] == "publish"  # the marker outlives its own rewind
    # the publication itself is untouched: a rewind unsays turns, not tags
    assert client.get(pub["url"]).status_code == 200


def test_restore_validations(scripted):
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    _run(client, "s1", "!text hi")
    events = client.get("/api/sessions/s1/events?wait=0").json()["events"]
    user_seq = next(e["seq"] for e in events if e["type"] == "user")
    assert client.post("/api/sessions/s1/restore", json={}).status_code == 400
    assert (
        client.post("/api/sessions/s1/restore", json={"seq": user_seq}).status_code
        == 400
    )


def test_branch_from_a_version_opens_where_it_was_published(scripted):
    """Fork the origin session and rewind the child to the version's
    commit: the child opens with the files and the conversation as they
    stood at that publish, with its own universe from there."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    _run(client, "s1", _script("/workspace/app/index.html", "one", "made one"))
    pub = _publish(client, "s1")
    _run(client, "s1", _script("/workspace/app/index.html", "two", "made two"))

    # the origin is READ, not moved — staged work and all
    origin = registry.get("s1")
    head = origin.ws.head
    origin.ws.files.fs.write("/workspace/scratch.txt", b"mid-thought")
    assert origin.ws.uncommitted

    r = client.post(f"/api/apps/{pub['token']}/versions/v1/branch")
    assert r.status_code == 200, r.text
    child = registry.get(r.json()["name"])
    assert child.ws.files.fs.read("/workspace/app/index.html") == b"one"
    assert len(_run_ids(registry, child.name)) == 1
    assert not child.ws.files.fs.exists("/workspace/scratch.txt")
    # nothing about the origin moved: not its head, not its staged work
    assert origin.ws.head == head
    assert origin.ws.uncommitted
    assert origin.ws.files.fs.read("/workspace/app/index.html") == b"two"
    origin.ws.discard()  # so the delete below isn't testing a dirty branch

    client.delete("/api/sessions/s1")
    gone = client.post(f"/api/apps/{pub['token']}/versions/v1/branch")
    assert gone.status_code == 404
    assert "still served" in gone.json()["error"]


def test_branching_survives_an_edit_that_hid_the_marker(scripted):
    """The child's transcript is PROJECTED at the publish, not cut after
    it. Editing back past a publish leaves a truncate in the log whose
    cut precedes the marker; appending another cut cannot undo it, so a
    copied log would leave the child showing a transcript that stops
    before the state it actually holds."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    _run(client, "s1", _script("/workspace/a.txt", "one", "made one"))
    _run(client, "s1", _script("/workspace/app/index.html", "app", "made the app"))
    pub = _publish(client, "s1")
    _run(client, "s1", _script("/workspace/c.txt", "three", "made three"))
    # the edit rewinds to the SECOND prompt, cutting away the publish
    session = registry.get("s1")
    second = _user_seqs(session)[1]
    _edit(client, "s1", second, _script("/workspace/b.txt", "two", "made two instead"))
    visible = [e for _, e in sessions_mod.Registry._visible(session.events)]
    assert not any(e["type"] == "publish" for e in visible)  # hidden in the origin

    r = client.post(f"/api/apps/{pub['token']}/versions/v1/branch")
    assert r.status_code == 200, r.text
    child = registry.get(r.json()["name"])
    shown = [e for _, e in sessions_mod.Registry._visible(child.events)]
    assert shown[-1]["type"] == "publish"  # ends AT the publish
    # the two turns before it survived; the one after it never came, and
    # neither did the edit's replacement — both happened after the fork
    assert sum(1 for e in shown if e["type"] == "user") == 2
    assert not any("instead" in (e.get("text") or "") for e in shown)
    assert child.ws.files.fs.read("/workspace/a.txt") == b"one"
    assert child.ws.files.fs.read("/workspace/app/index.html") == b"app"
    assert not child.ws.files.fs.exists("/workspace/b.txt")
    assert not child.ws.files.fs.exists("/workspace/c.txt")


# -- files ----------------------------------------------------------------------


def test_files_tree_and_raw(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws
    ws.files.fs.makedirs("/workspace/app/screenshots", exist_ok=True)
    ws.files.fs.write("/workspace/notes.md", b"# hi")
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d494844520000000100000001080200000090"
        "7753de0000000c49444154089963f8cfc000000301010018dd8db0000000"
        "0049454e44ae426082"
    )
    ws.files.fs.write("/workspace/app/screenshots/shot-1.png", png)

    files = client.get("/api/sessions/s1/files").json()["files"]
    assert (
        "/workspace/notes.md" in files
        and "/workspace/app/screenshots/shot-1.png" in files
    )

    r = client.get("/api/sessions/s1/file", params={"path": "/workspace/notes.md"})
    assert r.status_code == 200 and r.text == "# hi"

    r = client.get(
        "/api/sessions/s1/file",
        params={"path": "/workspace/app/screenshots/shot-1.png"},
    )
    assert r.status_code == 200 and r.content == png
    assert r.headers["content-type"] == "image/png"

    assert (
        client.get("/api/sessions/s1/file", params={"path": "/nope"}).status_code == 404
    )


# -- upload ---------------------------------------------------------------------


def test_upload_lands_committed_with_notice(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    r = client.post("/api/sessions/s1/upload?name=data.csv", content=b"a,b\n1,2\n")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "path": "/workspace/uploads/data.csv", "size": 8}
    assert session.ws.files.fs.read("/workspace/uploads/data.csv") == b"a,b\n1,2\n"
    # committed, so an edit's rewind extends to uploads; as the human's
    # upload, not the agent's file_write, so a trace tells them apart
    (commit,) = session.ws.log(limit=1)
    assert commit.info == {"tool": "upload", "path": "/workspace/uploads/data.csv"}
    assert commit.id == session.ws.head
    # transcript notice
    assert any(
        e["type"] == "notice" and "/workspace/uploads/data.csv" in e["text"]
        for e in session.events
    )

    # basename-only: traversal-ish names collapse to a safe filename
    r = client.post("/api/sessions/s1/upload?name=../../etc/passwd", content=b"x")
    assert r.json()["path"] == "/workspace/uploads/passwd"

    assert client.post("/api/sessions/s1/upload", content=b"x").status_code == 400
    assert (
        client.post("/api/sessions/nope/upload?name=x", content=b"x").status_code == 404
    )


def test_upload_multi_file_parallel(studio):
    """N parallel uploads — the workspace lock serializes the writes;
    every file lands and every write minted its own commit."""
    from concurrent.futures import ThreadPoolExecutor

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    before = len(list(session.ws.log()))

    def up(i: int):
        return client.post(
            f"/api/sessions/s1/upload?name=f{i}.txt", content=f"file {i}".encode()
        ).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = list(pool.map(up, range(6)))
    assert codes == [200] * 6
    for i in range(6):
        assert (
            session.ws.files.fs.read(f"/workspace/uploads/f{i}.txt")
            == f"file {i}".encode()
        )
    assert len(list(session.ws.log())) == before + 6  # one commit per file


def test_upload_size_cap(studio):
    client, _ = studio
    client.post("/api/sessions", json={"name": "s1"})
    r = client.post(
        "/api/sessions/s1/upload?name=big.bin",
        content=b"x",
        headers={"content-length": "999999999"},
    )
    assert r.status_code == 413


# -- data stack -------------------------------------------------------------------


def test_data_stack_granted_when_installed(studio):
    pytest.importorskip("pandas")
    pytest.importorskip("matplotlib")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    cfg = registry.get("s1").ws.runtime.python_config
    names = {
        getattr(g, "module", None).__name__ for group in cfg.modules for g in group
    }
    assert {"numpy", "pandas", "matplotlib"} <= names


# -- turn lifecycle ---------------------------------------------------------------


def test_turn_task_is_referenced_and_done_precedes_next_user(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions/s1/chat", json={"message": "one"})
    session = registry.get("s1")
    assert session.turn_task is not None  # strong ref: no GC'd turns
    _collect_until_done(client, "s1")
    client.post("/api/sessions/s1/chat", json={"message": "two"})
    events = _collect_until_done(client, "s1", since=0)
    kinds = [e["type"] for e in events]
    # every `user` is preceded by a completed turn: done before release
    first_done = kinds.index("done")
    second_user = kinds.index("user", 1)
    assert first_done < second_user


def test_event_cap_never_swallows_done(studio):
    import asyncio

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.events.extend({"type": "text", "delta": "x"} for _ in range(20_000))

    asyncio.run(session.emit({"type": "text", "delta": "dropped"}))
    asyncio.run(session.emit({"type": "done"}))
    kinds = [e["type"] for e in session.events[-2:]]
    assert "done" in kinds  # control events bypass the cap
    assert not any(e.get("delta") == "dropped" for e in session.events)


def test_preview_answers_cors_preflight(studio):
    """A JSON POST from app code is a non-simple request: the opaque-
    origin iframe preflights with OPTIONS first. No preflight answer =
    the browser blocks the real request regardless of its headers."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    r = client.options(
        "/preview/s1/api/count",
        headers={
            "origin": "null",
            "access-control-request-method": "POST",
            "access-control-request-headers": "content-type",
        },
    )
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == "*"
    assert "POST" in r.headers["access-control-allow-methods"]
    assert r.headers["access-control-allow-headers"] == "content-type"
    # and the preflighted request itself still dispatches
    r = client.post(
        "/preview/s1/api/count", headers={"content-type": "application/json"}
    )
    assert r.status_code == 200


def test_preview_sends_cors_for_sandboxed_iframe(studio):
    """The preview iframe is an opaque origin (sandbox without
    allow-same-origin), so the app's own fetches need CORS — and the
    iframe must NOT be able to reach the studio API (no such header
    there)."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    r = client.get("/preview/s1/api/count")
    assert r.headers["access-control-allow-origin"] == "*"
    r = client.get("/api/sessions")
    assert "access-control-allow-origin" not in r.headers


def test_session_manifest_survives_restart(studio, tmp_path):
    """The rail should list sessions from prior server runs — the
    workspaces persist, so the listing must too (lazily openable)."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    assert reborn.list() == [
        {
            "name": "s1",
            "title": "New session",
            "description": None,
            "busy": False,
            "model": None,
            "delegates": 0,
            "delegate_count": 0,
            "delegates_running": 0,
        }
    ]
    # and it opens lazily with its files intact
    registry.get("s1").ws.files.write("keep.txt", "here")
    session = reborn.open("s1")
    assert session.ws.files.fs.read("keep.txt") == b"here"
    reborn.close()


def test_events_since_must_be_int(studio):
    client, _ = studio
    client.post("/api/sessions", json={"name": "s1"})
    r = client.get("/api/sessions/s1/events?since=banana&wait=0")
    assert r.status_code == 400


def test_transcript_survives_restart(studio, tmp_path):
    """The event log is durable jsonl: a reborn registry reloads the
    transcript, and the same cursor feed serves history and live —
    no special casing for either."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions/s1/chat", json={"message": "hello"})
    events = _collect_until_done(client, "s1")

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    session = reborn.open("s1")
    assert [e["type"] for e in session.events] == [e["type"] for e in events]
    assert session.events[0]["type"] == "user"
    assert session.events[0]["text"] == "hello"
    assert session.events[0]["head"]  # the undo anchor rides the user event
    reborn.close()


def test_transcript_compacts_deltas_and_survives_reload(studio):
    """Delta granularity is a wire concern: at each non-delta boundary
    contiguous text/thinking runs merge into single events (seq of the
    run's first chunk), the jsonl carries only the compacted form, and
    a reload reconstructs the identical transcript. Reasoning turns
    used to burn thousands of log entries; undone timelines then hit
    the old lifetime cap ('event log full') — gone with the window."""
    import asyncio
    import json as _json

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    async def turn():
        await session.emit({"type": "user", "text": "go", "head": "h1"})
        for chunk in ("thi", "nk ", "hard"):
            await session.emit({"type": "thinking", "delta": chunk})
        for chunk in ("hello ", "world"):
            await session.emit({"type": "text", "delta": chunk})
        await session.emit({"type": "done", "run_id": "r1", "head": "h1"})

    asyncio.run(turn())

    kinds = [(e["type"], e["seq"]) for e in session.events]
    # 7 emitted -> 4 stored; merged events keep their run's FIRST seq
    assert kinds == [("user", 0), ("thinking", 1), ("text", 4), ("done", 6)]
    assert session.events[1]["delta"] == "think hard"
    assert session.events[2]["delta"] == "hello world"
    assert session.next_seq == 7

    # the jsonl holds exactly the compacted form
    lines = [_json.loads(x) for x in session.log_path.read_text().splitlines()]
    assert [e["seq"] for e in lines] == [0, 1, 4, 6]

    # legacy (pre-seq, granular) logs collapse on load with positional seqs
    legacy = session.log_path.with_name("legacy.jsonl")
    legacy.write_text(
        "\n".join(
            _json.dumps(e)
            for e in [
                {"type": "user", "text": "hi"},
                {"type": "text", "delta": "a"},
                {"type": "text", "delta": "b"},
                {"type": "done"},
            ]
        )
        + "\n"
    )
    loaded = sessions_mod.Registry._load_events(legacy)
    assert [(e["type"], e["seq"]) for e in loaded] == [
        ("user", 0),
        ("text", 1),
        ("done", 3),
    ]
    assert loaded[1]["delta"] == "ab"


def test_a_reader_inside_a_merged_run_gets_the_rest_of_it(studio):
    """A delta run merges at its boundary under its first chunk's seq.
    A reader that had part of the run before then (a follower a chunk
    behind when the boundary landed, or a page resubscribing from where
    its stream dropped mid-reply) gets the rest of the run next, as one
    delta, then the event after it: the reply it shows ends whole
    instead of cut off where it was. The feed hands a merged run out
    under its last chunk's seq, so a reader that had it whole resumes
    after it and never gets its tail twice."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    s = session.next_seq

    async def follow(since: int, *, then=None) -> list:
        """What the feed gives from ``since`` up to ``done``, as
        (cursor, type, delta), with ``then`` run after the first."""
        follower = session.follow(since)
        got = []
        while not got or got[-1][1] != "done":
            cursor, e = await asyncio.wait_for(anext(follower), 5)
            got.append((cursor, e["type"], e.get("delta", "")))
            if then is not None and len(got) == 1:
                then()
        await follower.aclose()
        return got

    def rest_of_the_reply():
        session.publish({"type": "text", "delta": "second "})
        session.publish({"type": "text", "delta": "reply."})
        session.publish({"type": "done"})

    session.publish({"type": "user", "text": "go"})
    session.publish({"type": "thinking", "delta": "hm"})
    session.publish({"type": "text", "delta": "The "})
    # the follower reads the reply's first chunk, and the rest of it
    # lands with the boundary that merges the run before it reads on
    assert asyncio.run(follow(s + 2, then=rest_of_the_reply)) == [
        (s + 2, "text", "The "),
        (s + 4, "text", "second reply."),
        (s + 5, "done", ""),
    ]

    done = (s + 5, "done", "")
    # resubscribing from inside the run, after any of its chunks
    assert asyncio.run(follow(s + 3)) == [(s + 4, "text", "second reply."), done]
    assert asyncio.run(follow(s + 4)) == [(s + 4, "text", "reply."), done]
    # from before the run: the run whole, under its last chunk's seq;
    # from there on, nothing of it again
    assert asyncio.run(follow(s)) == [
        (s, "user", ""),
        (s + 1, "thinking", "hm"),
        (s + 4, "text", "The second reply."),
        done,
    ]
    assert asyncio.run(follow(s + 5)) == [done]

    def polled(since: int) -> list[tuple[str, str]]:
        r = client.get(f"/api/sessions/s1/events?since={since}&wait=0")
        return [(e["type"], e.get("delta", "")) for e in r.json()["events"]]

    # a poller resuming from inside the run too
    assert polled(s + 3) == [("text", "second reply."), ("done", "")]
    assert polled(s + 2) == [("text", "The second reply."), ("done", "")]


def test_memory_window_drops_head_but_seqs_stay_monotonic(studio, monkeypatch):
    """The in-memory list is a tail WINDOW, not a lifetime cap: old
    (flushed) events fall off, seqs keep counting, and a poller asking
    from an ancient seq just gets the surviving tail."""
    import asyncio

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    monkeypatch.setattr(session_mod, "MAX_EVENTS", 4)

    async def spam():
        for i in range(10):
            await session.emit({"type": "notice", "text": f"n{i}"})

    asyncio.run(spam())
    assert len(session.events) == 4
    assert [e["seq"] for e in session.events] == [6, 7, 8, 9]
    assert session.next_seq == 10
    data = client.get("/api/sessions/s1/events?since=0&wait=0").json()
    assert [e["seq"] for e in data["events"]] == [6, 7, 8, 9]
    assert data["next"] == 10


def test_event_log_tolerates_torn_lines(studio, tmp_path):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    log = registry.get("s1").log_path
    log.write_text('{"type": "user", "text": "ok"}\n{"type": "trunc')  # crash mid-write
    assert sessions_mod.Registry._load_events(log) == [
        {"type": "user", "text": "ok", "seq": 0}
    ]


# -- synchronized restore ---------------------------------------------------------


class FakeChatDb:
    """The two agno db methods the rewind touches."""

    def __init__(self) -> None:
        self.record = None

    def get_session(self, session_id, session_type=None, **kw):
        return self.record

    def upsert_session(self, record, **kw):
        self.record = record


def _turn(client, session: str, message: str) -> None:
    # From the cursor the POST hands back, not from 0: a second turn
    # polled from 0 sees the FIRST turn's `done` and returns while the
    # new one is still running.
    started = client.post(f"/api/sessions/{session}/chat", json={"message": message})
    _collect_until_done(client, session, since=started.json()["since"])


# -- edit: rewind + retry as one verb ---------------------------------------------


def _user_seqs(session) -> list[int]:
    return [e["seq"] for e in session.events if e["type"] == "user"]


@pytest.fixture
def scripted(tmp_path):
    """A registry over the REAL stack: agno's run loop, WorkspaceTools,
    the workspace and the store db all execute — only the LLM is faked,
    by directives riding in the user message (see dummy.py). The chat
    lives in the branch now, so nothing short of a real agent can show
    that a rewind takes the files and the memory together."""
    from nontainer_studio.dummy import DummyModel

    registry = sessions_mod.Registry(
        model_factory=lambda spec=None: DummyModel(), store=tmp_path
    )
    with TestClient(server.build_app(registry)) as client:
        yield client, registry
    registry.close()


def test_a_command_that_fails_ends_as_a_failed_call(scripted):
    """A command that exits non-zero is a failed call on either loop,
    though the terminal tool itself ran: the outcome decides, as the
    stored run (and its trace) says."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    started = client.post(
        "/api/sessions/s1/chat",
        json={
            "message": '!tool terminal {"command": "exit 3"}\n'
            '!tool file_write {"path": "a.txt", "content": "a"}\n!text done'
        },
    )
    events = _collect_until_done(client, "s1", since=started.json()["since"])
    ended = {e["name"]: e["is_error"] for e in events if e["type"] == "tool_end"}
    assert ended == {"terminal": True, "file_write": False}


def _script(path: str, content: str, reply: str) -> str:
    """One scripted turn: write a file, then say so."""
    return f"!tool file_write {json.dumps({'path': path, 'content': content})}\n!text {reply}"


def _run(client, session: str, message: str) -> list[dict]:
    """Run a turn and wait for ITS done, not a previous turn's."""
    r = client.post(f"/api/sessions/{session}/chat", json={"message": message})
    assert r.status_code == 200, r.text
    return _collect_until_done(client, session, since=r.json()["since"])


def _edit(client, session: str, seq: int, message: str):
    r = client.post(
        f"/api/sessions/{session}/edit", json={"seq": seq, "message": message}
    )
    if r.status_code == 200:
        _collect_until_done(client, session, since=r.json()["since"])
    return r


def _record_turns(monkeypatch) -> list[list[str]]:
    """The user messages each of the agent's own requests carried (not
    a naming or summary call's), on either loop."""
    seen: list[list[str]] = []

    async def record(plan):
        if plan.offered:
            seen.append(plan.users)

    loops.patch_reply(monkeypatch, record)
    return seen


def _run_ids(registry, name: str) -> list[str]:
    """The agent's memory, as the branch holds it."""
    return [run.run_id for run in _stored_runs(registry, name)]


def test_a_long_conversation_is_compacted_and_the_transcript_says_so(
    tmp_path, monkeypatch
):
    """Past the budget, the earlier turns reach the model as one
    summary, and a marker in the transcript says how many turns it
    covers and what it says. The transcript itself keeps every turn."""
    from nontainer.compaction import folds

    from nontainer_studio.dummy import DummyModel

    seen = _record_turns(monkeypatch)
    monkeypatch.setenv("NONTAINER_STUDIO_COMPACT_TOKENS", "1000")
    registry = sessions_mod.Registry(
        model_factory=lambda spec=None: DummyModel(), store=tmp_path
    )
    with TestClient(server.build_app(registry)) as client:
        client.post("/api/sessions", json={"name": "s1"})
        # Cross the threshold on conversation content alone, even with a
        # short primer or a tokenizer that discounts repeated whitespace.
        first = "turn 0" + " sample" * 1500
        _run(client, "s1", first)
        events = _run(client, "s1", "turn 1")
        session = registry.get("s1")
        [fold] = folds(session.ws)
        log = [e for e in session.events if e["type"] in ("user", "compaction")]
    registry.close()

    [marker] = [e for e in events if e["type"] == "compaction"]
    assert marker["turns"] == 1 and marker["summary"] == fold.summary
    assert marker["tokens_before"] >= 1000
    # the model's request carried the summary, not turn 0
    last = seen[-1]
    assert first not in last and last[-1] == "turn 1"
    assert any(text.endswith(fold.summary) for text in last)
    # the transcript keeps both turns, with the marker between them
    assert [e["type"] for e in log] == ["user", "user", "compaction"]


def test_the_agent_remembers_every_earlier_turn(tmp_path, monkeypatch):
    """Past agno's default window of three runs, the first turn is still
    in what the model is sent. With that default, an agent asked about
    work it had delegated five runs earlier no longer had the turns in
    which it asked."""
    from nontainer_studio.dummy import DummyModel

    seen = _record_turns(monkeypatch)
    registry = sessions_mod.Registry(
        model_factory=lambda spec=None: DummyModel(), store=tmp_path
    )
    with TestClient(server.build_app(registry)) as client:
        client.post("/api/sessions", json={"name": "s1"})
        for i in range(5):
            _run(client, "s1", f"turn {i}")
    registry.close()

    assert seen[-1] == [f"turn {i}" for i in range(5)]


def test_edit_rewinds_files_and_memory_in_one_restore(scripted):
    """Editing an earlier prompt restores the workspace to that turn's
    pre-turn head — and the conversation lives in the same branch, so
    that ONE call unwrites the turn's file and unsays its run. The
    transcript cut is an appended `truncate` event; the log stays
    append-only."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    _run(client, "s1", _script("/workspace/a.txt", "A", "wrote a"))
    _run(client, "s1", _script("/workspace/b.txt", "B", "wrote b"))
    before = _run_ids(registry, "s1")
    assert len(before) == 2

    seq = _user_seqs(session)[1]
    assert (
        _edit(
            client, "s1", seq, _script("/workspace/c.txt", "C", "wrote c")
        ).status_code
        == 200
    )

    assert session.ws.files.fs.read("/workspace/a.txt") == b"A"
    assert not session.ws.files.fs.exists("/workspace/b.txt")
    assert session.ws.files.fs.read("/workspace/c.txt") == b"C"

    after = _run_ids(registry, "s1")
    assert after[0] == before[0]  # the kept turn is the same run
    assert before[1] not in after  # the rewound one is gone
    assert len(after) == 2  # and the rerun landed in its place

    kinds = [e["type"] for e in session.events]
    cut = kinds.index("truncate")
    assert session.events[cut]["to"] == seq
    assert kinds[cut + 1] == "user"


def test_edit_the_first_message_leaves_nothing_behind(scripted):
    """Nothing precedes the first turn, so its pre-turn head is the
    empty conversation over the seeded workspace."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _run(client, "s1", _script("/workspace/a.txt", "A", "wrote a"))
    before = _run_ids(registry, "s1")

    seq = _user_seqs(session)[0]
    assert (
        _edit(
            client, "s1", seq, _script("/workspace/z.txt", "Z", "wrote z")
        ).status_code
        == 200
    )

    assert not session.ws.files.fs.exists("/workspace/a.txt")
    assert session.ws.files.fs.read("/workspace/z.txt") == b"Z"
    after = _run_ids(registry, "s1")
    assert len(after) == 1 and after != before


def test_a_second_edit_rewinds_to_its_own_anchor(scripted):
    """Every user event carries the head its own turn began from, so
    editing a REPLACEMENT prompt rewinds to where that turn started —
    not to the state of the turn it replaced."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    _run(client, "s1", _script("/workspace/a.txt", "A", "wrote a"))
    _run(client, "s1", _script("/workspace/b.txt", "B", "wrote b"))
    kept = _run_ids(registry, "s1")[0]

    first_cut = _user_seqs(session)[1]
    assert (
        _edit(
            client, "s1", first_cut, _script("/workspace/v2.txt", "2", "wrote v2")
        ).status_code
        == 200
    )
    second_cut = _user_seqs(session)[-1]
    assert second_cut > first_cut
    assert (
        _edit(
            client, "s1", second_cut, _script("/workspace/v3.txt", "3", "wrote v3")
        ).status_code
        == 200
    )

    assert session.ws.files.fs.read("/workspace/a.txt") == b"A"
    for gone in ("b.txt", "v2.txt"):
        assert not session.ws.files.fs.exists(f"/workspace/{gone}")
    assert session.ws.files.fs.read("/workspace/v3.txt") == b"3"
    after = _run_ids(registry, "s1")
    assert len(after) == 2 and after[0] == kept


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_a_kept_run_persists_through_the_store_db(scripted):
    """Keeping an aborted run rewrites the stored run in place (agno's
    history builder skips error/cancelled runs, so the turn's real work
    would vanish from memory). Over the branch db that is a re-upsert of
    a run the branch already holds — allowed, and committed."""
    from agno.db.base import SessionType
    from agno.run.base import RunStatus

    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _run(client, "s1", _script("/workspace/a.txt", "A", "wrote a"))

    record = registry.db.get_session(session_id="s1", session_type=SessionType.AGENT)
    run_id = record.runs[-1].run_id
    record.runs[-1].status = RunStatus.error
    registry.db.upsert_session(record)

    turns._keep_aborted_run(session, run_id, "credit balance too low")

    stored = registry.db.get_session(session_id="s1", session_type=SessionType.AGENT)
    repaired = stored.runs[-1]
    assert repaired.run_id == run_id
    assert repaired.status == RunStatus.completed
    assert "credit balance too low" in repaired.messages[-1].content


def test_the_conversation_survives_a_restart(scripted, tmp_path):
    """No handoff: the conversation is in the branch, so a registry
    rebuilt over the same store reads it back with the files."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    _run(client, "s1", _script("/workspace/a.txt", "A", "wrote a"))
    ids = _run_ids(registry, "s1")
    assert ids
    registry.close()

    from nontainer_studio.dummy import DummyModel

    reborn = sessions_mod.Registry(
        model_factory=lambda spec=None: DummyModel(), store=tmp_path
    )
    assert _run_ids(reborn, "s1") == ids
    assert reborn.open("s1").ws.files.fs.read("/workspace/a.txt") == b"A"
    reborn.close()


def test_fork_inherits_files_conversation_and_the_parents_db(scripted):
    """One kvgit operation carries files, cache, cwd and the agent's
    memory; the transcript is copied so the human reads what the agent
    remembers; the app db is NAMED, not copied, because it is a handle
    to an external store and a branch does not clone production."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    parent = registry.get("s1")
    _run(client, "s1", _script("/workspace/a.txt", "A", "wrote a"))
    parent.db.execute("CREATE TABLE IF NOT EXISTS notes (t TEXT)")
    parent.db.execute("INSERT INTO notes VALUES (?)", ("parent",))

    r = client.post("/api/sessions/s1/fork", json={"conversation": "inherit"})
    assert r.status_code == 200
    name = r.json()["name"]
    assert name != "s1"
    child = registry.get(name)

    assert child.ws.files.fs.read("/workspace/a.txt") == b"A"
    assert _run_ids(registry, name) == _run_ids(registry, "s1")
    assert conversation.index_of(child.ws).session == name
    assert [e["type"] for e in child.events] == [e["type"] for e in parent.events]

    assert child.db is parent.db  # one handle per file, so writes queue
    assert child.db.query("SELECT t FROM notes") == [("parent",)]
    child.db.execute("INSERT INTO notes VALUES (?)", ("child",))
    assert parent.db.query("SELECT t FROM notes") == [("parent",), ("child",)]
    # the child's row names the parent's file: no copy, and no path
    # invented out of either name
    assert _db_of(registry, name) == _db_of(registry, "s1")

    # the parent kept its own universe, whole
    assert parent.ws.files.fs.read("/workspace/a.txt") == b"A"
    assert conversation.index_of(parent.ws).session == "s1"
    assert {row["name"] for row in registry.list()} == {"s1", name}


def test_a_fork_of_a_fork_keeps_naming_the_root_db(scripted):
    """A db id is minted once, at the root of the lineage: a chain of
    forks names one file and not a chain of copies."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    root = registry.get("s1")
    root.db.execute("CREATE TABLE IF NOT EXISTS notes (t TEXT)")

    child = registry.get(client.post("/api/sessions/s1/fork", json={}).json()["name"])
    grandchild = registry.get(
        client.post(f"/api/sessions/{child.name}/fork", json={}).json()["name"]
    )

    grandchild.db.execute("INSERT INTO notes VALUES (?)", ("grandchild",))
    assert root.db.query("SELECT t FROM notes") == [("grandchild",)]
    rel = _db_of(registry, "s1")
    assert _db_of(registry, child.name) == rel
    assert _db_of(registry, grandchild.name) == rel


def test_a_new_session_starts_with_a_clean_db_under_an_id_of_its_own(studio, tmp_path):
    """Only a fork names somebody else's store. A session opened by
    name mints an id for its db — an id, not the name: a slug is
    reused the moment its session is deleted, and a path that is a
    slug would hand the next holder a dead session's rows."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    registry.get("s1").db.execute("CREATE TABLE t (v TEXT)")

    client.post("/api/sessions", json={"name": "s2"})
    other = registry.get("s2")
    assert other.db.query("SELECT name FROM sqlite_master WHERE name='t'") == []

    rel = _db_of(registry, "s2")
    assert re.fullmatch(r"dbs/[0-9a-f]{16}\.sqlite", rel), rel
    assert rel != _db_of(registry, "s1")
    assert (tmp_path / rel).exists()
    assert not (tmp_path / "dbs" / "s2.sqlite").exists()


def test_a_reborn_name_starts_empty_beside_the_fork_that_kept_the_store(
    scripted, tmp_path
):
    """The whole reason a db has an id. The origin is deleted while its
    fork still names the file, so the file stays and the slug goes
    free — and the next session to draw that slug mints an id of its
    own, reads nothing, and cannot write into what the fork is still
    reading."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    origin = registry.get("s1")
    origin.db.execute("CREATE TABLE notes (t TEXT)")
    origin.db.execute("INSERT INTO notes VALUES (?)", ("the fork's rows",))
    fork = registry.get(client.post("/api/sessions/s1/fork", json={}).json()["name"])
    shared = _db_of(registry, "s1")

    assert client.delete("/api/sessions/s1").json() == {"ok": True}
    assert (tmp_path / shared).exists()  # the fork still names it

    client.post("/api/sessions", json={"name": "s1"})
    reborn = registry.get("s1")
    assert _db_of(registry, "s1") != shared
    assert reborn.db is not fork.db
    assert reborn.db.query("SELECT name FROM sqlite_master WHERE name='notes'") == []

    reborn.db.execute("CREATE TABLE notes (t TEXT)")
    reborn.db.execute("INSERT INTO notes VALUES (?)", ("mine",))
    assert fork.db.query("SELECT t FROM notes") == [("the fork's rows",)]


def test_fork_fresh_keeps_the_files_and_drops_the_chat(scripted):
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    _run(client, "s1", _script("/workspace/a.txt", "A", "wrote a"))

    r = client.post("/api/sessions/s1/fork", json={"conversation": "fresh"})
    assert r.status_code == 200
    child = registry.get(r.json()["name"])
    assert child.ws.files.fs.read("/workspace/a.txt") == b"A"
    assert _run_ids(registry, child.name) == []
    assert child.events == []
    # and the fork is a working session, not a husk
    _run(client, child.name, _script("/workspace/b.txt", "B", "wrote b"))
    assert len(_run_ids(registry, child.name)) == 1


def test_fork_refuses_a_turn_in_flight_a_dirty_workspace_and_a_bad_mode(scripted):
    """kvgit refuses to fork a branch with staged changes, and a fork of
    half a turn would be a state no commit ever held."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    session.ws.files.fs.write("/workspace/staged.txt", b"mid-turn")
    assert session.ws.uncommitted
    assert client.post("/api/sessions/s1/fork", json={}).status_code == 409
    session.ws.commit()

    session.turn_lock.acquire()
    try:
        assert client.post("/api/sessions/s1/fork", json={}).status_code == 409
    finally:
        session.turn_lock.release()

    r = client.post("/api/sessions/s1/fork", json={"conversation": "sideways"})
    assert r.status_code == 400
    # nothing was minted by either refusal
    assert [row["name"] for row in registry.list()] == ["s1"]


def test_edit_validations(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _turn(client, "s1", "one")
    seq = _user_seqs(session)[0]

    post = lambda body: client.post("/api/sessions/s1/edit", json=body)  # noqa: E731
    assert post({"seq": seq, "message": "  "}).status_code == 400
    assert post({"seq": "0", "message": "x"}).status_code == 400
    assert post({"seq": True, "message": "x"}).status_code == 400
    assert post({"seq": len(session.events) + 5, "message": "x"}).status_code == 400
    assert post({"seq": seq + 1, "message": "x"}).status_code == 400  # not a user event

    session.turn_lock.acquire()  # simulate a running turn
    try:
        assert post({"seq": seq, "message": "x"}).status_code == 409
    finally:
        session.turn_lock.release()
    # failed edits never leak the lock
    assert not session.busy


# -- a2ui egress: turn-level A2UI v0.9 projection ---------------------------------


class PlotlyArtifactAgent(FakeAgent):
    """A turn with prose plus a tool result naming a plotly artifact."""

    async def arun(self, message, stream=True, stream_events=True):
        self.seen.append(message)
        result = "plotted it\n[ui artifacts: fig -> /workspace/ui/fig.plotly.json]"
        yield SimpleNamespace(
            event="ToolCallCompleted",
            tool=SimpleNamespace(tool_name="run_python", result=result),
        )
        yield SimpleNamespace(event="RunContent", content="here you go")


class SilentAgent(FakeAgent):
    """A turn that produces no prose and no artifacts — just a tool call."""

    async def arun(self, message, stream=True, stream_events=True):
        self.seen.append(message)
        yield SimpleNamespace(
            event="ToolCallCompleted",
            tool=SimpleNamespace(tool_name="terminal", result="ok"),
        )


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_a2ui_projects_a_turn_into_a_v0_9_surface(studio):
    """One turn (prose + a plotly artifact) → createSurface,
    updateComponents, updateDataModel — surface id from the done seq, prose
    a Text component, the chart bound into the data model, cursor on every
    message."""
    import json as _json

    client, registry = studio
    registry._build_agent = lambda *a, **k: PlotlyArtifactAgent()
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    # real bytes in the workspace so read_bytes finds the spec (the
    # projection reads the file to build the Chart + data model)
    spec = {"data": [{"x": [1], "y": [2]}], "layout": {"title": "hi"}}
    session.ws.files.fs.write(
        "/workspace/ui/fig.plotly.json", _json.dumps(spec).encode()
    )

    client.post("/api/sessions/s1/chat", json={"message": "plot it"})
    events = _collect_until_done(client, "s1")
    done_seq = next(e["seq"] for e in events if e["type"] == "done")

    data = client.get("/api/sessions/s1/a2ui?wait=0").json()
    messages = data["messages"]
    verbs = [next(k for k in m if k not in ("version", "cursor")) for m in messages]
    assert verbs == ["createSurface", "updateComponents", "updateDataModel"]

    surface_id = f"s1-turn-{done_seq}"
    assert messages[0]["createSurface"]["surfaceId"] == surface_id
    # the driving event's cursor rides every message (snapshot too)
    assert all(m["cursor"] == done_seq for m in messages)
    assert all(m["version"] == "v0.9" for m in messages)

    comps = messages[1]["updateComponents"]["components"]
    text = next(c for c in comps if c.get("component") == "Text")
    assert text["text"] == "here you go"
    chart = next(c for c in comps if c.get("component") == "Chart")
    assert chart["spec"] == {"path": "/artifacts/fig/spec"}

    dm = messages[2]["updateDataModel"]
    assert dm["surfaceId"] == surface_id and dm["value"] == spec
    assert data["next"] == session.next_seq


def test_a2ui_snapshot_cursor_misses_nothing_published_mid_projection(
    studio, monkeypatch
):
    """The snapshot's cursor is read with the snapshot: an event that
    lands while it is projected is past the cursor, so the next poll
    has it."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.publish({"type": "notice", "text": "before"})
    feed = server._A2uiTurns.feed
    late: list[int] = []

    def feed_then_publish(self, seq, event):
        if not late:
            session.publish({"type": "notice", "text": "during"})
            late.append(session.next_seq - 1)
        return feed(self, seq, event)

    monkeypatch.setattr(server._A2uiTurns, "feed", feed_then_publish)
    data = client.get("/api/sessions/s1/a2ui?wait=0").json()
    assert data["next"] <= late[0]
    events = client.get(f"/api/sessions/s1/events?since={data['next']}&wait=0")
    assert late[0] in [e["seq"] for e in events.json()["events"]]


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_a2ui_empty_turn_emits_nothing(studio):
    """A turn with no prose and no artifacts renders no surface."""
    client, registry = studio
    registry._build_agent = lambda *a, **k: SilentAgent()
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions/s1/chat", json={"message": "quiet"})
    _collect_until_done(client, "s1")
    data = client.get("/api/sessions/s1/a2ui?wait=0").json()
    assert data["messages"] == []


def test_a2ui_edit_voids_the_rewound_surface(studio):
    """An edit's `truncate` deletes every surface at-or-after the cut via
    the v0.9-native deleteSurface (cursor = the truncate seq), while the
    replacement turn gets a fresh surface."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    _turn(client, "s1", "one")  # default FakeAgent: prose-only surface
    before = client.get("/api/sessions/s1/a2ui?wait=0").json()["messages"]
    created = [m for m in before if "createSurface" in m]
    assert len(created) == 1
    first_surface = created[0]["createSurface"]["surfaceId"]

    seq = _user_seqs(session)[0]
    r = client.post("/api/sessions/s1/edit", json={"seq": seq, "message": "one v2"})
    assert r.status_code == 200
    _collect_until_done(client, "s1", since=r.json()["since"] - 1)

    after = client.get("/api/sessions/s1/a2ui?wait=0").json()["messages"]
    # the rewound surface is deleted, cursor = the truncate event's seq
    trunc_seq = next(e["seq"] for e in session.events if e["type"] == "truncate")
    deletes = [m for m in after if "deleteSurface" in m]
    assert any(
        d["deleteSurface"]["surfaceId"] == first_surface and d["cursor"] == trunc_seq
        for d in deletes
    )
    # both the original and the replacement surface show in the projection
    surfaces = [m["createSurface"]["surfaceId"] for m in after if "createSurface" in m]
    assert first_surface in surfaces and len(surfaces) == 2


def test_a2ui_since_resumes_like_the_native_feed(studio):
    """?since= filters the snapshot to messages at-or-after the cursor, so a
    consumer resumes without re-receiving turns it already has."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _turn(client, "s1", "one")
    first = client.get("/api/sessions/s1/a2ui?wait=0").json()
    first_cursor = first["messages"][0]["cursor"]
    _turn(client, "s1", "two")

    # resume just past the first turn: only the second turn's messages
    resumed = client.get(
        f"/api/sessions/s1/a2ui?wait=0&since={first_cursor + 1}"
    ).json()["messages"]
    assert resumed and all(m["cursor"] > first_cursor for m in resumed)
    assert client.get("/api/sessions/s1/a2ui?since=banana&wait=0").status_code == 400


def test_unmatched_api_gets_cors_teaching_404(studio):
    """An app in the preview iframe using absolute urls escapes its
    /preview/{name}/ prefix and lands on the studio origin — without
    CORS headers the sandboxed (opaque-origin) iframe sees only an
    unexplained CORS block. The fallback answers readably."""
    client, _ = studio
    r = client.get("/api/explorer")
    assert r.status_code == 404
    assert r.headers["access-control-allow-origin"] == "*"
    assert "RELATIVE urls" in r.text and "/preview/" in r.text

    # preflight for a JSON POST from the iframe
    r = client.options(
        "/api/explorer", headers={"access-control-request-headers": "content-type"}
    )
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == "*"

    # real API routes are untouched (registered before the fallback)
    assert client.get("/api/sessions").status_code == 200


# -- stop: graceful mid-turn cancel ------------------------------------------------


class CancellableAgent(FakeAgent):
    """Streams forever until acancel_run flips the flag, then ends the
    stream with RunCancelled (the agno contract)."""

    def __init__(self) -> None:
        super().__init__()
        import asyncio

        self.cancelled = asyncio.Event()
        self.cancel_requests: list[str] = []

    async def acancel_run(self, run_id: str) -> bool:
        self.cancel_requests.append(run_id)
        self.cancelled.set()
        return True

    async def arun(self, message, stream=True, stream_events=True):
        self.seen.append(message)
        yield SimpleNamespace(event="RunContent", content="working…", run_id="run-9")
        await self.cancelled.wait()
        yield SimpleNamespace(event="RunCancelled", run_id="run-9")


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_cancel_stops_the_turn_and_keeps_it_in_memory(studio):
    client, registry = studio
    agent = CancellableAgent()
    registry._build_agent = lambda *a, **k: agent
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    chat_db = FakeChatDb()
    session.driver.agent.db = chat_db
    from agno.run.base import RunStatus

    chat_db.record = SimpleNamespace(
        runs=[SimpleNamespace(run_id="run-9", status=RunStatus.cancelled, messages=[])]
    )

    client.post("/api/sessions/s1/chat", json={"message": "long job"})
    deadline = time.monotonic() + 5  # wait for the stream to reveal run_id
    while session.run_id is None and time.monotonic() < deadline:
        time.sleep(0.02)
    r = client.post("/api/sessions/s1/cancel", json={})
    assert r.status_code == 200 and agent.cancel_requests == ["run-9"]

    events = _collect_until_done(client, "s1")
    assert any(e["type"] == "notice" and e["text"] == "turn stopped" for e in events)
    assert not session.busy and session.run_id is None
    # the cancelled run was kept: memory holds the partial work
    run = chat_db.record.runs[0]
    assert run.status == RunStatus.completed
    assert "stopped by the user" in run.messages[-1].content


def test_cancel_when_idle_409s(studio):
    client, _ = studio
    client.post("/api/sessions", json={"name": "s1"})
    assert client.post("/api/sessions/s1/cancel", json={}).status_code == 409


# -- aborted runs: kept in memory ---------------------------------------------------


class ExplodingAgent(FakeAgent):
    """Streams some real work, then dies (billing/transport error)."""

    async def arun(self, message, stream=True, stream_events=True):
        self.seen.append(message)
        run_id = f"run-{len(self.seen)}"
        yield SimpleNamespace(event="RunContent", content="working…", run_id=run_id)
        raise RuntimeError("credit balance too low")


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_aborted_run_is_kept_in_memory_and_not_resumed(studio):
    """A turn killed mid-flight must not vanish from the agent's
    memory: the stored run flips error -> completed with a closing
    note (agno's history builder skips error runs). An exception out of
    the run loop is not a provider hiccup, so nothing resumes it."""
    from agno.run.base import RunStatus

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    exploding = ExplodingAgent()
    chat_db = FakeChatDb()
    exploding.db = chat_db
    _drive_with(session, exploding)
    # simulate agno having stored the errored run (as it really does)
    chat_db.record = SimpleNamespace(
        runs=[SimpleNamespace(run_id="run-1", status=RunStatus.error, messages=[])]
    )

    client.post("/api/sessions/s1/chat", json={"message": "build it"})
    events = _collect_until_done(client, "s1")
    assert any(e["type"] == "error" for e in events)  # failure surfaced
    assert not any(e["type"] == "notice" for e in events)  # no resume

    run = chat_db.record.runs[0]
    assert run.status == RunStatus.completed  # memory retained
    assert "turn aborted early" in run.messages[-1].content
    assert "credit balance" in run.messages[-1].content


class RunErrorAgent(FakeAgent):
    """Streams some real work, then reports a provider failure as a
    RunError EVENT and ends cleanly — agno's behavior once the model
    call's retries are spent. No exception ever raises, so only the
    event flags the death. The resume fails the same way."""

    def __init__(self) -> None:
        super().__init__()
        self.continued: list[dict] = []

    async def arun(self, message, stream=True, stream_events=True):
        self.seen.append(message)
        run_id = f"run-{len(self.seen)}"
        yield SimpleNamespace(event="RunContent", content="working…", run_id=run_id)
        yield SimpleNamespace(
            event="RunError", content="Provider returned error", run_id=run_id
        )

    async def acontinue_run(self, **kwargs):
        self.continued.append(kwargs)
        yield SimpleNamespace(event="RunContinued", run_id=kwargs["run_id"])
        yield SimpleNamespace(
            event="RunError",
            content="Provider still returning error",
            run_id=kwargs["run_id"],
        )


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_a_provider_error_the_resume_cannot_clear_is_kept_in_memory(studio):
    """The equal-grouse amnesia: a provider error arrives as a RunError
    STREAM EVENT, the stream ends cleanly, and the turn resumes the run.
    When every resume fails too, the stored status=error run would
    vanish from the agent's memory without keeping — 'please continue'
    then replans from scratch while the workspace holds all the work."""
    from agno.run.base import RunStatus

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    erroring = RunErrorAgent()
    chat_db = FakeChatDb()
    erroring.db = chat_db
    _drive_with(session, erroring)
    chat_db.record = SimpleNamespace(
        runs=[SimpleNamespace(run_id="run-1", status=RunStatus.error, messages=[])]
    )

    client.post("/api/sessions/s1/chat", json={"message": "build it"})
    events = _collect_until_done(client, "s1")

    # resumed in place, as many times as the schedule allows, and only
    # then given up on
    resume = {
        "run_id": "run-1",
        "session_id": "s1",
        "stream": True,
        "stream_events": True,
    }
    assert erroring.continued == [resume] * len(turns.RESUME_BACKOFFS)
    notices = [e["text"] for e in events if e["type"] == "notice"]
    assert notices[0] == "provider error — resuming the turn where it stopped"
    assert len(notices) == len(turns.RESUME_BACKOFFS)
    # one error, naming the provider and carrying the latest message
    (error,) = [e["message"] for e in events if e["type"] == "error"]
    assert error.startswith("the model provider failed 4 times in a row")
    assert "Provider still returning error" in error

    run = chat_db.record.runs[0]
    assert run.status == RunStatus.completed  # memory retained
    assert "turn aborted early" in run.messages[-1].content
    assert "Provider still returning error" in run.messages[-1].content


def test_arrow_pool_is_fork_safe_from_first_import():
    """Arrow's default mimalloc pool segfaults in forked children
    (observed: SIGSEGV in libarrow's mi_thread_init, 'multi-threaded
    process forked'). Sandbox workers fork from sandtrap's forkserver
    broker rather than from the server process now, but the broker
    inherits this process's environment — and preload_grants imports
    pyarrow into it — so the pin still has to be set here. pyarrow
    reads ARROW_DEFAULT_MEMORY_POOL at import, and importing pandas
    imports pyarrow, so the package __init__ must win the race. A
    subprocess proves the end state, immune to whatever this test
    process already imported."""
    import subprocess
    import sys

    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import nontainer_studio, pyarrow;"
            "print(pyarrow.default_memory_pool().backend_name)",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "system"


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_keeping_leaves_healthy_runs_alone(studio):
    from agno.run.base import RunStatus

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    chat_db = FakeChatDb()
    chat_db.record = SimpleNamespace(
        runs=[SimpleNamespace(run_id="run-1", status=RunStatus.completed, messages=[])]
    )
    session.driver.agent.db = chat_db

    turns._keep_aborted_run(session, "run-1", "whatever")
    assert chat_db.record.runs[0].messages == []  # untouched


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_keeping_an_aborted_run_never_raises(studio, caplog):
    """It runs on every failing ending of a turn, some of them already
    unwinding; a db that fails must cost the note, not the turn."""

    class BrokenDb:
        def get_session(self, **kw):
            raise OSError("disk gone")

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.driver.agent.db = BrokenDb()

    turns._keep_aborted_run(session, "run-1", "whatever")
    assert "could not keep aborted run run-1" in caplog.text


def test_published_urls_survive_restart(studio, tmp_path):
    """A version is a store-scoped tag and the db is the app's own file,
    so a restart reopens the app from the manifest alone — no session
    involved, nothing to reconstruct."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _seed_db_app(session)
    session.db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
    session.db.execute("INSERT INTO t VALUES ('before-restart')")
    pub = client.post("/api/sessions/s1/publish").json()
    assert client.get(f"{pub['url']}api/names").json() == {"names": ["before-restart"]}

    # "restart": a fresh registry over the same store, sessions unopened
    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    with TestClient(server.build_app(reborn)) as client2:
        r = client2.get(f"{pub['url']}api/names")
        assert r.status_code == 200
        assert r.json() == {"names": ["before-restart"]}  # the app's own db
        assert client2.get("/apps/not-a-real-token/").status_code == 404
    reborn.close()


def test_known_sessions_open_lazily_on_get(studio, tmp_path):
    """After a restart, a manifest-known session must serve GETs
    (events, files, preview probe) without waiting for a POST — a
    reloaded browser tab points at yesterday's session immediately.
    Unknown names still 404 (GETs never create sessions)."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    with TestClient(server.build_app(reborn)) as client2:
        assert client2.get("/api/sessions/s1/events?wait=0").status_code == 200
        assert client2.get("/api/sessions/s1/app").json() == {"exists": False}
        assert client2.get("/api/sessions/ghost/events?wait=0").status_code == 404
    reborn.close()


def test_app_probe_flips_when_app_lands(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    assert client.get("/api/sessions/s1/app").json() == {"exists": False}
    _seed_app(registry.get("s1").ws)
    assert client.get("/api/sessions/s1/app").json() == {"exists": True}


def test_ui_dir_exists_from_the_start(studio):
    """Agents predictably savefig straight into /workspace/ui instead of
    assigning objects to `ui` — the near-miss should work, not
    FileNotFoundError (VFS open doesn't create parents)."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws
    assert ws.files.fs.isdir("/workspace/ui")
    result = ws.run_python("open('/workspace/ui/x.png', 'wb').write(b'png-ish')")
    assert not result.error
    assert ws.files.fs.read("/workspace/ui/x.png") == b"png-ish"


def test_error_truncation_keeps_the_exception_line(studio):
    """Tracebacks cap by cutting the MIDDLE: the final line (the
    exception) is the whole point of the message."""
    from nontainer_studio.turns import _short_middle

    trace = (
        "Traceback (most recent call last):\n"
        + "\n".join(f'  File "<x>", line {i}, in frame_{i}' for i in range(200))
        + "\nFileNotFoundError: No such file or directory: '/workspace/ui/plot.png'"
    )
    capped = _short_middle(trace)
    assert len(capped) <= 2_100
    assert capped.startswith("Traceback")
    assert capped.endswith(
        "FileNotFoundError: No such file or directory: '/workspace/ui/plot.png'"
    )
    assert "…[truncated]…" in capped
    # short messages pass through untouched
    assert _short_middle("boom") == "boom"


class LongExplodingAgent(FakeAgent):
    async def arun(self, message, stream=True, stream_events=True):
        self.seen.append(message)
        yield SimpleNamespace(event="RunContent", content="working…", run_id="run-1")
        raise RuntimeError("x" * 5_000 + " THE ACTUAL ERROR")


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_error_event_tail_survives_capping(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _drive_with(registry.get("s1"), LongExplodingAgent())
    client.post("/api/sessions/s1/chat", json={"message": "go"})
    events = _collect_until_done(client, "s1")
    error = next(e for e in events if e["type"] == "error")
    assert error["message"].endswith("THE ACTUAL ERROR")
    assert len(error["message"]) < 2_200


# -- delete -----------------------------------------------------------------------


def test_delete_removes_the_whole_universe(studio, tmp_path):
    """Delete takes the workspace branch, the transcript and the chat
    record. Not the db: it is an external store this session may share
    with a fork or a published app, so no deletion removes one. Its
    published apps are NOT part of that universe either — see the next
    test."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.ws.files.write("keep.txt", "data")
    _seed_app(session.ws)
    client.post("/api/sessions/s1/upload?name=u.txt", content=b"x")
    db = tmp_path / _db_of(registry, "s1")
    assert db.exists()
    assert (tmp_path / "events" / "s1.jsonl").exists()

    assert client.delete("/api/sessions/s1").json() == {"ok": True}

    assert client.get("/api/sessions").json()["sessions"] == []
    assert client.get("/api/sessions/s1/events?wait=0").status_code == 404
    assert db.exists()  # nobody names it now; the sweep is what collects it
    assert not (tmp_path / "events" / "s1.jsonl").exists()

    # recreating the name is a FRESH universe — the branch really died
    # (an orphaned branch would resurrect the old files here)
    client.post("/api/sessions", json={"name": "s1"})
    reborn = registry.get("s1")
    assert not reborn.ws.files.fs.exists("keep.txt")
    assert not reborn.ws.files.fs.exists("/workspace/app/index.html")


def test_the_sweep_collects_the_db_files_no_row_names(studio, tmp_path):
    """Deleting a session drops its row, not its file — the file may be
    a fork's store or the one an app is serving over, and counting
    referrers at every delete is a rule that has to be got right in
    four places. The sweep is the one place instead: it reads the
    manifest, keeps what it names, and removes the rest."""
    client, registry = studio
    for name in ("keeper", "doomed"):
        client.post("/api/sessions", json={"name": name})
    _seed_app(registry.get("keeper").ws)
    token = _publish(client, "keeper")["token"]
    kept = _db_of(registry, "keeper")
    gone = _db_of(registry, "doomed")

    assert client.delete("/api/sessions/doomed").json() == {"ok": True}
    assert (tmp_path / gone).exists()  # a deletion never removes a db

    assert registry.sweep_dbs() == [gone]

    assert not (tmp_path / gone).exists()
    # the live session's file stays, and so does the one the app names
    assert (tmp_path / kept).exists()
    assert _app_db_of(registry, token) == kept
    assert registry.sweep_dbs() == []


def test_the_sweep_keeps_a_db_a_fork_still_names(studio, tmp_path):
    """The rule the sweep exists to make simple: the origin is deleted
    while its fork's row still names the file, so the file is not an
    orphan and the fork keeps reading it."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    origin = registry.get("s1")
    origin.db.execute("CREATE TABLE notes (t TEXT)")
    origin.db.execute("INSERT INTO notes VALUES (?)", ("the fork's rows",))
    fork = registry.get(client.post("/api/sessions/s1/fork", json={}).json()["name"])
    shared = _db_of(registry, "s1")

    assert client.delete("/api/sessions/s1").json() == {"ok": True}
    assert registry.sweep_dbs() == []

    assert (tmp_path / shared).exists()
    assert fork.db.query("SELECT t FROM notes") == [("the fork's rows",)]


def test_the_sweep_leaves_a_file_it_still_holds_open(studio, tmp_path, caplog):
    """A handle in the map is a connection something asked for.
    Unlinking the file under it would not fail anything — the writes
    would simply go nowhere — so an unnamed file that is open is
    logged and left for the next sweep, which takes it once the
    connection is closed."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    stray = "dbs/deadbeefdeadbeef.sqlite"
    with registry._lock:
        registry._db_handle(stray).execute("CREATE TABLE t (v TEXT)")

    with caplog.at_level("INFO", logger="nontainer_studio.manifest"):
        assert registry.sweep_dbs() == []
    assert stray in "\n".join(caplog.messages)
    assert (tmp_path / stray).exists()

    with registry._lock:
        registry._dbs.pop(stray).close()
    assert registry.sweep_dbs() == [stray]
    assert not (tmp_path / stray).exists()


def test_the_sweep_runs_when_the_registry_opens(studio, tmp_path):
    """Every restart tidies up: the files a previous run's deletions
    left behind are collected before anything is served."""
    client, registry = studio
    for name in ("keeper", "doomed"):
        client.post("/api/sessions", json={"name": name})
    orphan = _db_of(registry, "doomed")
    kept = _db_of(registry, "keeper")
    assert client.delete("/api/sessions/doomed").json() == {"ok": True}
    assert (tmp_path / orphan).exists()
    registry.close()

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    try:
        assert not (tmp_path / orphan).exists()
        assert (tmp_path / kept).exists()
    finally:
        reborn.close()


def test_an_open_that_fails_leaves_no_handle_behind(studio, tmp_path):
    """A failed open leaves nothing: not the manifest reservation, and
    not the connection it minted on the way. A handle left in the map
    holds the file open for the life of the process AND stops the
    sweep collecting it — the two together make one failed click a
    permanent leak."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "keeper"})

    made = []
    handle = registry._db_handle
    registry._db_handle = lambda rel: made.append((rel, handle(rel))) or made[-1][1]
    registry._assemble = lambda *a, **k: 1 / 0
    try:
        with pytest.raises(ZeroDivisionError):
            registry.open("doomed")
    finally:
        del registry._db_handle, registry._assemble

    rel, db = made[-1]
    assert rel not in registry._dbs
    with pytest.raises(sqlite3.ProgrammingError):  # the connection went too
        db.query("SELECT 1")
    assert "doomed" not in registry.known()
    # and the file it minted is an orphan the sweep can take
    assert registry.sweep_dbs() == [rel]


def test_an_open_that_fails_closes_the_workspace_it_opened(studio, tmp_path):
    """The other half of leaving nothing behind: an open workspace pins
    its branch, so a session that never came up would hold one for the
    life of the process — and every verb that removes a branch closes
    the session first, which is a step nothing can take for a session
    that does not exist."""
    client, registry = studio
    closed = []
    store_open = registry._store.open

    def spy(name, **kw):
        ws = store_open(name, **kw)
        ws.close = lambda close=ws.close: (closed.append(name), close())[1]
        return ws

    registry._store.open = spy
    registry._assemble = lambda *a, **k: 1 / 0
    try:
        with pytest.raises(ZeroDivisionError):
            registry.open("doomed")
    finally:
        registry._store.open = store_open
        del registry._assemble

    assert closed == ["doomed"]
    # nothing is holding the branch, so the name opens for real
    assert registry.open("doomed").ws.files.fs.isdir("/workspace/skills")


def test_an_open_whose_cleanup_fails_still_raises_the_real_error(studio):
    """A close that throws on the way out must not become the error the
    caller sees: the reason the open failed is the one worth reading,
    and a masked one sends the reader after the wrong fault."""
    client, registry = studio
    store_open = registry._store.open

    def spy(name, **kw):
        ws = store_open(name, **kw)
        ws.close = lambda: (_ for _ in ()).throw(RuntimeError("close blew up"))
        return ws

    registry._store.open = spy
    registry._assemble = lambda *a, **k: 1 / 0
    try:
        with pytest.raises(ZeroDivisionError):
            registry.open("doomed")
    finally:
        registry._store.open = store_open
        del registry._assemble


def test_the_sweep_refuses_a_manifest_it_cannot_read(studio, tmp_path, caplog):
    """Destructive cleanup never runs on a reference set it could not
    load. Every other reader answers an unparseable manifest with an
    empty one — a page that 404s beats a page that 500s — but for the
    one caller that DELETES what the manifest does not mention, an
    empty answer means every store on the install."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    db = tmp_path / _db_of(registry, "s1")
    registry.release("s1")  # no handle held: only the manifest protects it
    (tmp_path / "sessions.json").write_text("{not json at all")

    with caplog.at_level("WARNING", logger="nontainer_studio.manifest"):
        assert registry.sweep_dbs() == []
    assert "sessions.json" in "\n".join(caplog.messages)
    assert db.exists()


def test_the_sweep_refuses_a_manifest_it_cannot_open(studio, tmp_path, caplog):
    """Unreadable is the same answer as unparseable: a fault on the
    read is not a store with nothing in it."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    db = tmp_path / _db_of(registry, "s1")
    registry.release("s1")  # no handle held: only the manifest protects it
    path = tmp_path / "sessions.json"
    path.chmod(0o000)
    try:
        with caplog.at_level("WARNING", logger="nontainer_studio.manifest"):
            assert registry.sweep_dbs() == []
    finally:
        path.chmod(0o644)
    assert db.exists()


def test_the_sweep_refuses_when_the_manifest_names_nothing(studio, tmp_path, caplog):
    """A manifest that parses but names no session and no app, beside
    db files that exist, is far more likely a truncated write than a
    store that emptied itself — so the sweep says what it would have
    taken and takes none of it."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    rel = _db_of(registry, "s1")
    registry.release("s1")  # no handle held: only the manifest protects it
    (tmp_path / "sessions.json").write_text("{}")

    with caplog.at_level("WARNING", logger="nontainer_studio.manifest"):
        assert registry.sweep_dbs() == []
    assert rel in "\n".join(caplog.messages)  # what it would have taken
    assert (tmp_path / rel).exists()


def test_the_sweep_on_a_brand_new_store_takes_nothing(tmp_path):
    """No manifest and no db files is a store nobody has used yet, not
    a fault: the sweep has nothing to read and nothing to collect."""
    fresh = tmp_path / "fresh"
    registry = sessions_mod.Registry(model_factory=lambda *a: None, store=fresh)
    try:
        assert not (fresh / "sessions.json").exists()
        assert registry.sweep_dbs() == []
    finally:
        registry.close()


def test_delete_busy_409s_and_unknown_404s(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.turn_lock.acquire()
    try:
        assert client.delete("/api/sessions/s1").status_code == 409
    finally:
        session.turn_lock.release()
    assert client.delete("/api/sessions/nope").status_code == 404


def test_delete_leaves_other_sessions_alone(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions", json={"name": "s2"})
    registry.get("s2").ws.files.write("mine.txt", "s2 data")
    client.delete("/api/sessions/s1")
    assert client.get("/api/sessions").json()["sessions"] == [
        {
            "name": "s2",
            "title": "New session",
            "description": None,
            "busy": False,
            "model": None,
            "delegates": 0,
            "delegate_count": 0,
            "delegates_running": 0,
        }
    ]
    assert registry.get("s2").ws.files.fs.read("mine.txt") == b"s2 data"


# -- models: registry, per-session switching --------------------------------------


def test_provider_spec_parsing(monkeypatch):
    from nontainer_studio import providers

    assert providers.parse_spec("dummy") == ("dummy", "dummy")
    assert providers.parse_spec("openrouter:deepseek/deepseek-v4-flash") == (
        "openrouter",
        "deepseek/deepseek-v4-flash",
    )
    # bare provider -> its default model
    provider, model = providers.parse_spec("anthropic")
    assert provider == "anthropic" and model
    # legacy bare model id rides the default provider
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert providers.parse_spec("claude-sonnet-5") == (
        "anthropic",
        "claude-sonnet-5",
    )
    with pytest.raises(ValueError):
        providers.parse_spec("nope:whatever")


def test_models_endpoint_reflects_env(studio, monkeypatch):
    client, _ = studio
    monkeypatch.setenv("NONTAINER_STUDIO_MODEL", "dummy")
    data = client.get("/api/models").json()
    assert data["default"] == "dummy"
    names = [p["name"] for p in data["providers"]]
    assert "dummy" in names  # advertised only because it's the default
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setenv("NONTAINER_STUDIO_MODEL", "openrouter")
    data = client.get("/api/models").json()
    assert data["default"] == "openrouter:anthropic/claude-sonnet-5.5"
    openrouter = next(p for p in data["providers"] if p["name"] == "openrouter")
    assert openrouter["models"]  # curated picks for the picker


def test_model_switch_persists_and_notices(studio, tmp_path):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    r = client.post("/api/sessions/s1/model", json={"model": "dummy"})
    assert r.json() == {"ok": True, "model": "dummy"}
    assert session.model == "dummy"
    assert any(
        e["type"] == "notice" and "model → dummy" in e["text"] for e in session.events
    )
    # the rail shows it, and a restart remembers it
    listed = client.get("/api/sessions").json()["sessions"]
    assert listed == [
        {
            "name": "s1",
            "title": "New session",
            "description": None,
            "busy": False,
            "model": "dummy",
            "delegates": 0,
            "delegate_count": 0,
            "delegates_running": 0,
        }
    ]
    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    assert reborn.open("s1").model == "dummy"
    reborn.close()

    # busy sessions can't switch; empty spec 400s
    session.turn_lock.acquire()
    try:
        assert (
            client.post("/api/sessions/s1/model", json={"model": "dummy"}).status_code
            == 409
        )
    finally:
        session.turn_lock.release()
    assert client.post("/api/sessions/s1/model", json={}).status_code == 400


# -- dummy model: the real agent loop, scripted -----------------------------------


def test_dummy_model_drives_real_agent(tmp_path):
    """The E2E test double: DummyModel fakes only the LLM — the agno
    run loop, WorkspaceTools, and the workspace all execute for real.
    Directives in the user message script the turn."""
    from nontainer_studio.dummy import DummyModel

    registry = sessions_mod.Registry(
        model_factory=lambda spec=None: DummyModel(), store=tmp_path
    )
    with TestClient(server.build_app(registry)) as client:
        client.post("/api/sessions", json={"name": "s1"})
        message = (
            '!tool file_write {"path": "/workspace/notes.md", "content": "scripted"}\n'
            "!text Wrote your note."
        )
        client.post("/api/sessions/s1/chat", json={"message": message})
        events = _collect_until_done(client, "s1")

        kinds = [e["type"] for e in events]
        assert "tool_start" in kinds and "tool_end" in kinds
        started = next(e for e in events if e["type"] == "tool_start")
        assert started["name"] == "file_write"
        assert (
            started["args"]["path"] == "/workspace/notes.md"
        )  # structured through agno
        reply = "".join(e["delta"] for e in events if e["type"] == "text")
        assert reply == "Wrote your note."
        # the tool REALLY ran: the workspace has the file, committed
        ws = registry.get("s1").ws
        assert ws.files.fs.read("/workspace/notes.md") == b"scripted"
        # and the done event carries the run mapping for undo
        done = next(e for e in events if e["type"] == "done")
        assert done["run_id"] and done["head"]
    registry.close()


# -- identity is a minted slug; the label is a title -----------------------------


def test_create_mints_a_slug_and_starts_untitled(studio):
    """No name in the body = the UI's "+ New": the server mints identity
    so nobody types it, and the session starts with no title."""
    client, registry = studio
    r = client.post("/api/sessions", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["title"] == "New session"
    # a pettable slug, and a legal session id (it names a branch, a db
    # file, a jsonl and every route)
    assert re.fullmatch(r"[a-z]+(-[a-z]+)+", body["name"]), body["name"]
    assert registry.get(body["name"]) is not None


def test_minted_names_are_unique(studio):
    client, _ = studio
    names = {client.post("/api/sessions", json={}).json()["name"] for _ in range(8)}
    assert len(names) == 8


def test_explicit_name_still_creates(studio):
    """The typed-name form stays for tests/scripting — it just never
    becomes the label."""
    client, registry = studio
    r = client.post("/api/sessions", json={"name": "s1"})
    assert r.json() == {"ok": True, "name": "s1", "title": "New session"}
    assert client.post("/api/sessions", json={"name": "s1"}).json()["name"] == "s1"
    assert client.post("/api/sessions", json={"name": "bad/name"}).status_code == 400


def test_title_resolution_user_outranks_agent(studio):
    """user > agent > default, and clearing the user's REVEALS the
    agent's latest rather than falling to the default."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    assert registry.title_of("s1") == "New session"

    registry.set_agent_title("s1", "Revenue dashboard")
    assert registry.title_of("s1") == "Revenue dashboard"

    r = client.post("/api/sessions/s1/title", json={"title": "Q3 numbers"})
    assert r.json()["title"] == "Q3 numbers"
    # the agent keeps suggesting; the human's choice still wins
    registry.set_agent_title("s1", "Something else")
    assert registry.title_of("s1") == "Q3 numbers"

    # clearing falls back to the agent's LATEST, not the default
    assert client.post("/api/sessions/s1/title", json={"title": ""}).json()[
        "title"
    ] == ("Something else")


def test_agent_titles_are_clamped(studio):
    """The agent writes this free-text: a newline would break the rail
    row and a novel would blow past it."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    registry.set_agent_title("s1", "  line one\nline two   \t spaced  ")
    assert registry.title_of("s1") == "line one line two spaced"
    registry.set_agent_title("s1", "x" * 200)
    assert registry.title_of("s1") == "x" * 60
    # blank/junk reads as "no title", never as ""
    registry.set_agent_title("s1", "   ")
    assert registry.title_of("s1") == "New session"


def test_rail_lists_newest_first(studio):
    """Slugs carry no order, so alphabetical would scatter new sessions
    into random rail slots — birthdays decide."""
    client, _ = studio
    first = client.post("/api/sessions", json={"name": "aaa"}).json()["name"]
    time.sleep(0.01)
    second = client.post("/api/sessions", json={"name": "zzz"}).json()["name"]
    listed = [s["name"] for s in client.get("/api/sessions").json()["sessions"]]
    assert listed == [second, first]  # newest first, NOT alphabetical


def test_titles_and_birthday_survive_restart(studio, tmp_path):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    registry.set_agent_title("s1", "Persisted title")

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    assert reborn.title_of("s1") == "Persisted title"
    reborn.close()


class Scripted:
    """A scripted stand-in for one of the summary generators.

    It answers with the next thing it was handed (a counted one once
    those run out), raises an exception it was handed instead of
    answering it, and keeps every call — so a test can assert the
    CADENCE as well as the answer.
    """

    def __init__(self, *answers, default: str = "Name") -> None:
        self.answers = list(answers)
        self.default = default
        self.calls: list[tuple] = []

    def __call__(self, spec, transcript):
        self.calls.append((spec, transcript))
        answer = (
            self.answers.pop(0) if self.answers else f"{self.default} {len(self.calls)}"
        )
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def titling(tmp_path, monkeypatch):
    """The `studio` fixture with the naming path armed: a registry that
    HAS a model (nothing is generated without one) and a stand-in where
    the model call would be.

    The plain `studio` fixture names nothing, which is why every other
    test in this file sees the transcripts it always saw.
    """
    titler = Scripted()
    titler.previous = []

    def summarize(spec, transcript, *, previous):
        titler.previous.append(previous)
        name = titler(spec, transcript)
        return summaries_mod.SessionSummary(name, f"About {name}") if name else None

    monkeypatch.setattr(summaries_mod, "generate_session_summary", summarize)
    registry = sessions_mod.Registry(
        model_factory=lambda *a: None, store=tmp_path, default_model="dummy"
    )
    _fake(registry)
    with TestClient(server.build_app(registry)) as client:
        yield client, registry, titler
    registry.close()


def _named_turn(client, registry, name: str, message: str) -> None:
    """Run a turn and wait for the whole TASK, not just its last event.

    The session is named after the turn's `done` — off the lock, so the
    next turn need not wait for it — and a test that stopped at the
    event would be racing the generator it is asserting about.
    """
    _turn(client, name, message)
    _wait_for_turn(registry, name)


def _wait_for_turn(registry, name: str) -> None:
    """Block until the session's turn task is finished, naming and all."""
    session = registry.get(name)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        task = session.turn_task
        if task is None or task.done():
            return
        time.sleep(0.01)
    raise AssertionError(f"{name}'s turn never finished")


def _titles(client, name: str, key: str = "title") -> list[str]:
    """The title events' labels — `title` is what the rail shows,
    `agent` the generated name stored beneath it."""
    events = client.get(f"/api/sessions/{name}/events?since=0&wait=0").json()["events"]
    return [e[key] for e in events if e["type"] == "title"]


def test_the_first_real_exchange_names_the_session(titling):
    """The studio names a session out of its own transcript — the agent
    is not asked and spends no turn on it."""
    client, registry, titler = titling
    client.post("/api/sessions", json={"name": "s1"})
    assert registry.title_of("s1") == "New session"

    _named_turn(client, registry, "s1", "chart the revenue csv")
    assert registry.title_of("s1") == "Name 1"
    # the shell relabels off the transcript, not the next rail poll
    assert _titles(client, "s1") == ["Name 1"]
    assert _titles(client, "s1", "description") == ["About Name 1"]
    assert titler.previous == [None]
    assert client.get("/api/sessions/s1").json()["description"] == "About Name 1"
    assert (
        client.get("/api/sessions").json()["sessions"][0]["description"]
        == "About Name 1"
    )

    assert len(titler.calls) == 1  # directory and detail reads use the cache

    # and what it read was this turn: both halves of the exchange, with
    # the tool call named
    spec, transcript = titler.calls[0]
    assert spec == "dummy"
    assert "user: chart the revenue csv" in transcript
    assert "assistant: hello world" in transcript
    assert "[tool] terminal" in transcript


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_a_turn_with_nothing_said_names_nothing(titling):
    """A turn that produced tool calls and no answer has nothing to name
    the session after — and a name read off one would be the name it
    keeps for the next five turns."""
    client, registry, titler = titling

    class QuietAgent(FakeAgent):
        async def arun(self, message, stream=True, stream_events=True):
            self.seen.append(message)
            yield SimpleNamespace(
                event="ToolCallStarted",
                tool=SimpleNamespace(tool_name="terminal", tool_args={}, run_id="r1"),
            )
            yield SimpleNamespace(event="RunCompleted")

    registry._build_agent = lambda *a, **k: QuietAgent()
    client.post("/api/sessions", json={"name": "s1"})
    _named_turn(client, registry, "s1", "do the thing")

    assert titler.calls == []
    assert registry.title_of("s1") == "New session"


def test_a_session_is_not_renamed_every_turn(titling):
    """A name that moved every turn is one the human has to re-read to
    find the session they left, and every generation is a model call."""
    client, registry, titler = titling
    client.post("/api/sessions", json={"name": "s1"})
    _named_turn(client, registry, "s1", "one")
    assert len(titler.calls) == 1

    for message in ("two", "three", "four", "five"):
        _named_turn(client, registry, "s1", message)
    assert len(titler.calls) == 1 and registry.title_of("s1") == "Name 1"

    # the fifth turn since the name was read is far enough
    _named_turn(client, registry, "s1", "six")
    assert len(titler.calls) == 2 and registry.title_of("s1") == "Name 2"

    # the cursor says which transcript that name came off
    entry = registry._manifest()["titles"]["s1"]
    assert entry["turns"] == 6 and entry["at_seq"] > 0


def test_a_human_title_hides_the_generated_name_but_does_not_stop_it(titling):
    """Theirs is the name that shows, and the generated one is kept
    current beneath it — so clearing theirs reveals a name for the
    session as it now stands, not the one it had when they renamed it."""
    client, registry, titler = titling
    client.post("/api/sessions", json={"name": "s1"})
    client.post("/api/sessions/s1/title", json={"title": "Mine"})

    for message in ("one", "two", "three", "four", "five", "six"):
        _named_turn(client, registry, "s1", message)
    # the cadence ran unchanged under their title: once on the first
    # exchange, once five turns later
    assert len(titler.calls) == 2
    assert registry._manifest()["titles"]["s1"]["agent"] == "Name 2"
    assert titler.previous == [
        None,
        summaries_mod.SessionSummary("Name 1", "About Name 1"),
    ]
    assert registry.description_of("s1") == "About Name 2"
    # and nothing the human is looking at moved, the title event
    # included — it carries the label in force, which is theirs
    assert registry.title_of("s1") == "Mine"
    assert _titles(client, "s1") == ["Mine", "Mine"]
    assert _titles(client, "s1", "agent") == ["Name 1", "Name 2"]

    # clearing reveals the latest generated name, not a stale one
    assert client.post("/api/sessions/s1/title", json={"title": ""}).json()[
        "title"
    ] == ("Name 2")


def test_an_older_naming_run_never_overwrites_a_newer_one(titling, monkeypatch):
    """Naming runs overlap: the turn lock is released before a session
    is named, so a second turn's run can start while the first's model
    call is still out, and they can finish in either order. The older
    answer describes a transcript the session has moved past — storing
    it would step the rail backwards, and announcing it would tell the
    shell to."""
    client, registry, titler = titling
    client.post("/api/sessions", json={"name": "s1"})
    _named_turn(client, registry, "s1", "one")
    assert registry.title_of("s1") == "Name 1"

    # every turn is due, so the two runs below both get as far as the
    # model call they are racing in
    monkeypatch.setattr(titles, "TITLE_TURNS", 0)
    asked, release, answered = [], threading.Event(), []

    def racing(spec, transcript, *, previous):
        asked.append(transcript)
        if len(asked) == 1:
            release.wait(10)  # the older run, held open past the newer
            return summaries_mod.SessionSummary("Stale name", "Stale description")
        return summaries_mod.SessionSummary("Newer name", "Newer description")

    monkeypatch.setattr(summaries_mod, "generate_session_summary", racing)
    older = threading.Thread(
        target=lambda: answered.append(registry.retitle(registry.get("s1")))
    )
    older.start()
    deadline = time.monotonic() + 10
    while not asked and time.monotonic() < deadline:
        time.sleep(0.01)
    assert asked, "the older run never reached its model call"

    # a whole turn, named, lands while the older run is still waiting
    _named_turn(client, registry, "s1", "two")
    assert registry.title_of("s1") == "Newer name"

    release.set()
    older.join(10)
    assert answered == [None]  # it stored nothing and says so
    assert registry.description_of("s1") == "Newer description"
    assert registry.title_of("s1") == "Newer name"
    assert _titles(client, "s1", "agent") == ["Name 1", "Newer name"]


def test_refresh_uses_the_completed_turn_even_if_the_next_has_started(titling):
    client, registry, titler = titling
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.publish({"type": "user", "text": "one"})
    session.publish({"type": "text", "delta": "answer"})
    source = titles.TitleSource.capture(session)
    session.publish({"type": "user", "text": "next prompt"})
    registry.retitle(session, source)
    assert titler.calls == [("dummy", "user: one\nassistant: answer")]
    assert registry._manifest()["titles"]["s1"]["at_seq"] == source.at_seq
    assert _titles(client, "s1", "description") == ["About Name 1"]


def test_deleted_session_cannot_name_a_reused_slug(titling, monkeypatch):
    client, registry, _ = titling
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.publish({"type": "user", "text": "one"})
    session.publish({"type": "text", "delta": "answer"})

    def late(spec, transcript, *, previous):
        registry.delete(session)
        registry.open("s1")
        return summaries_mod.SessionSummary("Old", "Old description")

    monkeypatch.setattr(summaries_mod, "generate_session_summary", late)
    assert registry.retitle(session) is None
    assert registry.get("s1") is not None and registry.get("s1") is not session
    assert registry.description_of("s1") is None
    assert registry.title_of("s1") == "New session"
    assert _titles(client, "s1") == []


def test_refresh_counts_from_cursor_when_old_events_roll_off(titling, monkeypatch):
    client, registry, titler = titling
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _named_turn(client, registry, "s1", "first topic")
    monkeypatch.setattr("nontainer_studio.session.MAX_EVENTS", 10)
    for i in range(5):
        session.publish({"type": "user", "text": str(i)})
        session.publish({"type": "text", "delta": "ok"})
        registry.retitle(session)
    assert len(titler.calls) == 2
    assert "first topic" not in titler.calls[-1][1]


def test_a_delegate_is_never_named(titling):
    """A delegate is labelled by the handle its parent gave it, and the
    rail lists no row for a name to go in."""
    client, registry, titler = titling
    client.post("/api/sessions", json={"name": "boss"})
    child = registry.open_delegate("boss", "boss.scout")

    session = registry.get(child.name)
    asyncio.run(_drive(session, "look into it"))
    assert registry.retitle(session) is None
    assert titler.calls == []


async def _drive(session, message: str) -> None:
    """One turn straight through `_run_turn`, without a route in front
    of it — a delegate's turns are not driven by the human's."""
    session.turn_lock.acquire()
    await turns._run_turn(session, message)


def test_a_generator_that_fails_leaves_the_name_alone(titling):
    """A name is never worth a turn: the model call is best-effort, and
    what the session was called stands."""
    client, registry, titler = titling
    titler.answers = ["First name", RuntimeError("no provider")]
    client.post("/api/sessions", json={"name": "s1"})
    for message in ("one", "two", "three", "four", "five", "six"):
        _named_turn(client, registry, "s1", message)

    assert len(titler.calls) == 2  # it tried again, and the try failed
    assert registry.title_of("s1") == "First name"
    assert registry.description_of("s1") == "About First name"
    assert registry._manifest()["titles"]["s1"]["turns"] == 1
    _named_turn(client, registry, "s1", "retry")
    assert titler.previous[-1] == summaries_mod.SessionSummary(
        "First name", "About First name"
    )
    assert registry.description_of("s1") == "About Name 3"


def test_a_generator_that_answers_nothing_names_nothing(titling):
    """An empty answer is not a name: nothing is stored and no event
    claims one was."""
    client, registry, titler = titling
    titler.answers = [None]
    client.post("/api/sessions", json={"name": "s1"})
    _named_turn(client, registry, "s1", "one")

    assert registry.title_of("s1") == "New session"
    assert _titles(client, "s1") == []


def test_openai_sessions_use_luna_for_summaries(titling):
    client, registry, titler = titling
    client.post("/api/sessions", json={"name": "s1"})
    registry.set_model(registry.get("s1"), "openai:gpt-5.6")
    _named_turn(client, registry, "s1", "one")
    assert titler.calls[0][0] == "openai:gpt-6-luna"


def test_the_summary_model_knob_wins(titling, monkeypatch):
    """Naming a transcript is a job a small, cheap model does as well as
    the one doing the building."""
    client, registry, titler = titling
    monkeypatch.setenv("NONTAINER_STUDIO_SUMMARY_MODEL", "openrouter:tiny")
    client.post("/api/sessions", json={"name": "s1"})
    _named_turn(client, registry, "s1", "one")
    assert titler.calls[0][0] == "openrouter:tiny"


def test_nothing_is_generated_without_a_model(studio):
    """A registry built with no default model has nothing to name a
    session with, and a summary is not the thing to go looking for a
    provider on the embedder's behalf."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _turn(client, "s1", "one")
    assert registry.retitle(registry.get("s1")) is None
    assert registry.title_of("s1") == "New session"


def test_no_tool_asks_the_agent_for_a_title(studio):
    """The studio names the session; the agent's tools are the ones it
    works with. The primer must not teach a verb that is gone either —
    it is the prompt-cache prefix, and a dead tool name in it costs a
    call to find out about."""
    pytest.importorskip("agno")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    # the fixture fakes _build_agent; call the real one
    agent = sessions_mod.Registry._build_agent(
        registry, "s1", registry.get("s1").ws, registry.get("s1").runtime
    )
    names = {getattr(t, "name", getattr(t, "__name__", "")) for t in agent.tools}
    assert "recommend_title" not in names
    assert "recommend_title" not in prompts.STUDIO_PRIMER


def _real_agent(registry, name: str):
    """The agent the `studio` fixture fakes out, built for real. Every
    claim about the primer or the tool list is a claim about this one."""
    pytest.importorskip("agno")
    session = registry.get(name)
    return sessions_mod.Registry._build_agent(
        registry,
        name,
        session.ws,
        session.runtime,
        delegates=session.delegates,
        inbox=session.inbox,
        wsgit=session.wsgit,
    )


def test_the_primer_names_only_verbs_the_session_carries(studio, monkeypatch):
    """The primer teaches terminal verbs, and a verb it names that the
    session does not carry costs a turn to discover. Each is wired by a
    call every session gets, so the claim is checked against the wiring
    rather than trusted."""
    monkeypatch.setenv("NONTAINER_STUDIO_WSGIT", "1")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    instructions = _real_agent(registry, "s1").instructions

    assert "ws-git" in prompts.VERSIONING_PRIMER
    for verb in ("ws-pytest", "ws-vitest"):
        assert verb in prompts.UNIT_TEST_PRIMER
    for verb in ("ws-git", "ws-pytest", "ws-vitest"):
        assert verb in session.ws.runtime.commands
        assert verb in instructions


def test_the_unit_test_verbs_are_taught_without_ws_git(studio):
    """`enable_apps` installs `ws-pytest` and `ws-vitest`; `ws-git` is a
    registration of its own. So a session without the versioning verb
    still carries the tier below a request, and is still told about
    it."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    instructions = _real_agent(registry, "s1").instructions

    assert session.wsgit is False
    assert "ws-git" not in instructions
    for verb in ("ws-pytest", "ws-vitest"):
        assert verb in session.ws.runtime.commands
        assert verb in instructions


def test_the_primer_says_where_else_a_delegate_can_start():
    """Which fork points exist is the studio's own answer: its sessions
    share one store, so any commit of any of them is one. The rest of
    what an ask takes is the `sessions` tool's own description, and
    saying it twice is how the two drift."""
    primer = prompts.DELEGATION_PRIMER
    assert "fork_from=<session>" in primer
    assert "`others` action" in primer  # how the agent learns the names
    assert "resume" in primer


# -- the two agent-facing knobs --------------------------------------------


def _tool_names(agent) -> set[str]:
    return {getattr(t, "name", getattr(t, "__name__", "")) for t in agent.tools}


def test_the_agent_gets_neither_ws_git_nor_the_sessions_tool_by_default(studio):
    """Unset, both knobs are off: the verb is not in the terminal the
    agent types into, the tool is not among its tools, and the primer
    names neither — a primer that taught either would cost a turn to
    find out it was not there."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    agent = _real_agent(registry, "s1")

    assert session.wsgit is False
    assert "ws-git" not in session.ws.runtime.commands
    assert "sessions" not in _tool_names(agent)
    assert "ws-git" not in agent.instructions
    assert "sessions" not in agent.instructions


def test_ws_git_in_the_terminal_is_not_found_by_default(scripted):
    """The other end of the same claim, typed: an agent that reaches for
    the verb is told there is no such command."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    events = _run(
        client, "s1", '!tool terminal {"command": "ws-git status"}\n!text tried it'
    )

    result = next(e for e in events if e["type"] == "tool_end")["result"]
    assert "ws-git" in result and "not found" in result


def test_the_wsgit_knob_puts_the_verb_back(studio, monkeypatch):
    """On, `register_wsgit` runs and the primer teaches the verb it
    installed."""
    monkeypatch.setenv("NONTAINER_STUDIO_WSGIT", "1")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    assert session.wsgit is True
    assert "ws-git" in session.ws.runtime.commands
    assert prompts.VERSIONING_PRIMER in _real_agent(registry, "s1").instructions


def test_the_sessions_knob_puts_the_tool_back(studio, monkeypatch):
    """The explicit tool setting retains the dedicated tool and primer."""
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", " Tool ")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    agent = _real_agent(registry, "s1")

    assert "sessions" in _tool_names(agent)
    assert prompts.DELEGATION_PRIMER in agent.instructions
    assert 'action="published"' in prompts.SESSIONS_TOOL_DESCRIPTION


def test_the_sessions_knob_brings_ws_git_with_it(studio, monkeypatch):
    """Delegation without the verb is the degraded half of itself: the
    delegate's files stay on its branch and its answer is all that
    comes back. So asking for the tool asks for the verb too — and the
    verb on its own is still versioning without delegation."""
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "1")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    agent = _real_agent(registry, "s1")

    assert config.wsgit_enabled() is True
    assert session.wsgit is True
    assert "ws-git" in session.ws.runtime.commands
    assert prompts.VERSIONING_PRIMER in agent.instructions
    assert "sessions" not in _tool_names(agent)
    assert prompts.TERMINAL_DELEGATION in agent.instructions
    assert prompts.NO_VERSIONING_PRIMER not in agent.instructions

    monkeypatch.delenv("NONTAINER_STUDIO_SESSIONS")
    monkeypatch.setenv("NONTAINER_STUDIO_WSGIT", "1")
    client.post("/api/sessions", json={"name": "s2"})
    assert registry.get("s2").wsgit is True
    assert "sessions" not in _tool_names(_real_agent(registry, "s2"))


def test_the_delegates_machinery_stands_with_the_tool_switched_off(studio):
    """Only the agent's handle is withheld. The session still holds its
    job table, the sweep still has something to sweep, and the route the
    rail reads still answers — they just never see a new delegate."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})

    assert registry.get("s1").delegates is not None
    r = client.get("/api/sessions/s1/delegates")
    assert r.status_code == 200 and r.json()["delegates"] == []
    registry.sweep()  # nothing to sweep, and no error finding that out


def test_the_humans_own_verbs_need_no_ws_git(scripted):
    """Rewind, publish, restore and fork are host-side workspace verbs
    over a history every session keeps. None of them types the terminal
    verb, so all four work in a session that does not carry it."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    assert registry.get("s1").wsgit is False

    _run(client, "s1", _script("/workspace/app/index.html", "one", "made one"))
    pub = _publish(client, "s1")
    marker = next(
        e
        for e in client.get("/api/sessions/s1/events?wait=0").json()["events"]
        if e["type"] == "publish"
    )
    _run(client, "s1", _script("/workspace/app/index.html", "two", "made two"))
    session = registry.get("s1")
    assert session.ws.files.fs.read("/workspace/app/index.html") == b"two"

    # restore to the publish marker: files and memory both go back
    assert (
        client.post("/api/sessions/s1/restore", json={"seq": marker["seq"]}).status_code
        == 200
    )
    assert session.ws.files.fs.read("/workspace/app/index.html") == b"one"
    assert client.get(pub["url"]).status_code == 200

    # rewind by editing the turn that made the file
    user_seq = next(
        e["seq"]
        for e in client.get("/api/sessions/s1/events?wait=0").json()["events"]
        if e["type"] == "user"
    )
    assert _edit(client, "s1", user_seq, "!text nothing at all").status_code == 200
    assert not session.ws.files.fs.exists("/workspace/app/index.html")

    # and a fork opens holding what its parent holds
    r = client.post("/api/sessions/s1/fork", json={})
    assert r.status_code == 200, r.text
    child = registry.get(r.json()["name"])
    assert child.ws.files.fs.isdir("/workspace/skills")


def test_the_published_skill_is_seeded_only_where_it_can_be_followed(
    studio, monkeypatch
):
    """A SKILL.md is text with no conditions in it, so a skill the
    session cannot follow is withheld at the seed. Starting from a
    published app takes the `sessions` tool's `published` action AND the
    ws-git verbs that read the origin tag it names — with the verb and
    no tool, there is nothing to list."""
    client, registry = studio

    client.post("/api/sessions", json={"name": "neither"})
    seeded = registry.get("neither").ws.files.fs.list("/workspace/skills")
    assert "building-apps" in seeded  # the ungated one is always there
    assert "starting-from-published" not in seeded

    # the verb alone is not enough: the workflow starts at the tool's
    # own listing, and this session has no tool
    monkeypatch.setenv("NONTAINER_STUDIO_WSGIT", "1")
    client.post("/api/sessions", json={"name": "verb-only"})
    verb_only = registry.get("verb-only")
    assert verb_only.wsgit is True
    assert "starting-from-published" not in verb_only.ws.files.fs.list(
        "/workspace/skills"
    )

    monkeypatch.delenv("NONTAINER_STUDIO_WSGIT")
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "1")  # brings the verb with it
    client.post("/api/sessions", json={"name": "both"})
    both = registry.get("both")
    assert both.wsgit is True
    assert "starting-from-published" in both.ws.files.fs.list("/workspace/skills")


def test_the_video_skill_teaches_delegation_only_where_it_can_be_followed(
    studio, monkeypatch
):
    """The long-video recipe asks delegates and merges their scenes
    back, so a session without the `sessions` tool and ws-git is not
    taught it; one with them is. No marker survives either way."""
    client, registry = studio

    def skill(name, which="making-videos"):
        fs = registry.get(name).ws.files.fs
        return fs.read(f"/workspace/skills/{which}/SKILL.md").decode()

    client.post("/api/sessions", json={"name": "solo"})
    assert "## Long videos with delegates" not in skill("solo")

    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "1")  # brings ws-git with it
    client.post("/api/sessions", json={"name": "director"})
    recipe = skill("director").split("## Long videos with delegates")[1]
    assert "Without media" in recipe
    assert "silent scene with an explicit duration" in recipe
    # A delegate is a fork and inherits this text, the depth cap or not;
    # the recipe tells one given a scene to build it, not to delegate.
    assert "If you are a\ndelegate given a scene, build it yourself" in skill(
        "director"
    )

    for name in ("solo", "director"):
        assert "<!--if:" not in skill(name) and "<!--endif" not in skill(name)
        # The local executor can simulate scheduled app routes.
        assert "ws-app-cron list" in skill(name, "building-apps")


def test_the_published_skill_follows_the_verb_the_session_got(studio, monkeypatch):
    """The gate reads the session's own ws-git answer, not the knob that
    asked for it: an executor that cannot carry the verb leaves the
    knob on and the verb absent, and a skill seeded on the knob alone
    would teach four spellings that are not there."""
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "1")
    monkeypatch.setenv("NONTAINER_STUDIO_WSGIT", "1")
    monkeypatch.setattr(sessions_mod, "register_wsgit", lambda ws: False)
    client, registry = studio

    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    assert session.wsgit is False
    assert "starting-from-published" not in session.ws.files.fs.list(
        "/workspace/skills"
    )


def test_the_app_skill_teaches_no_hidden_tool(studio):
    """The seeded app-building skill is read by every agent that builds
    anything. A paragraph in it about a tool the agent does not have
    sends it to type a name that is not there."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    text = (
        registry.get("s1")
        .ws.files.fs.read("/workspace/skills/building-apps/SKILL.md")
        .decode()
    )

    assert "ws-git" not in text
    assert 'action="published"' not in text


def test_app_verification_depends_on_the_component():
    primer = prompts.STUDIO_PRIMER
    assert "For a page, verify actual data and interactions with test_app" in primer
    assert "simulate the due time against testdb" in primer
    assert "Do both checks if both apply" in primer
    assert "Headless jobs need no page or browser check" in primer
    assert "ws-env reset test" in prompts.TEST_ENV_PRIMER
    assert "ws-curl --env test" in prompts.TEST_ENV_PRIMER
    assert "ws-curl --bind db=testdb" in prompts.BIND_TEST_PRIMER


def test_the_db_primer_says_the_store_is_shared():
    """An agent told its db is a copy would trust rows nobody else can
    see, and would not defend a handler against a concurrent writer."""
    assert "HANDLE to one external store" in prompts.DB_PRIMER
    assert "a fork" in prompts.DB_PRIMER
    assert "delegate" in prompts.DB_PRIMER
    assert "copies it" not in prompts.DB_PRIMER
    assert "the published app owns" not in prompts.STUDIO_PRIMER


def test_edit_rewinds_the_generated_title(titling, monkeypatch):
    """Rollback-follow: the session was named out of a conversation the
    edit is unsaying, so the title goes back to the one that was in
    force before the cut."""
    client, registry, titler = titling
    # every turn, so the two names the rewind is about are two turns
    # apart rather than ten
    monkeypatch.setattr(titles, "TITLE_TURNS", 1)
    titler.answers = ["First topic", "Second topic"]
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    _named_turn(client, registry, "s1", "one")
    assert registry.title_of("s1") == "First topic"
    _named_turn(client, registry, "s1", "two")
    assert registry.title_of("s1") == "Second topic"

    # Unsay turn two: the name it was given goes with it. This drives
    # the registry half directly — the /edit route then runs a FRESH
    # turn, which re-names and would mask the rewind we're asserting.
    seq = _user_seqs(session)[1]
    registry.rewind_to_event(session, seq)
    assert registry.title_of("s1") == "First topic"
    assert registry.description_of("s1") == "About First topic"


def test_rewind_discards_an_inflight_summary(titling, monkeypatch):
    client, registry, _ = titling
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _named_turn(client, registry, "s1", "first topic")
    _named_turn(client, registry, "s1", "discard this")
    monkeypatch.setattr(titles, "TITLE_TURNS", 1)

    def late(spec, transcript, *, previous):
        registry.rewind_to_event(session, _user_seqs(session)[1])
        return summaries_mod.SessionSummary("Stale", "Discard this")

    monkeypatch.setattr(summaries_mod, "generate_session_summary", late)
    assert registry.retitle(session) is None
    assert registry.description_of("s1") == "About Name 1"


def test_a_rewind_puts_the_cadence_cursor_back_with_the_name(titling):
    """The cadence counts from where a name was READ. Restoring the old
    name and leaving the new one's cursor behind would leave the session
    waiting out an interval measured against a transcript the edit has
    unsaid."""
    client, registry, titler = titling
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    _named_turn(client, registry, "s1", "one")  # named at turn 1
    for message in ("two", "three", "four", "five", "six"):
        _named_turn(client, registry, "s1", message)  # and again at six
    entry = registry._manifest()["titles"]["s1"]
    assert (entry["agent"], entry["turns"]) == ("Name 2", 6)

    # the registry half directly: the /edit route then runs a fresh
    # turn, which would move the cursor this is asserting about
    registry.rewind_to_event(session, _user_seqs(session)[5])
    entry = registry._manifest()["titles"]["s1"]
    assert (entry["agent"], entry["turns"]) == ("Name 1", 1)


def test_the_turn_that_replaces_an_edited_one_is_named(titling):
    """Which is what the restored cursor buys: the replacement sixth
    turn is as due as the one it replaces was."""
    client, registry, titler = titling
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    for message in ("one", "two", "three", "four", "five", "six"):
        _named_turn(client, registry, "s1", message)
    assert registry.title_of("s1") == "Name 2"

    seq = _user_seqs(session)[5]
    r = client.post("/api/sessions/s1/edit", json={"seq": seq, "message": "redo"})
    _collect_until_done(client, "s1", since=r.json()["since"] - 1)
    _wait_for_turn(registry, "s1")
    assert registry.title_of("s1") == "Name 3"
    assert titler.previous[-1] == summaries_mod.SessionSummary("Name 1", "About Name 1")


def test_a_restored_name_nothing_can_date_is_read_again(titling, monkeypatch):
    """A title event from before the cursor rode along says what the
    session was called and not when that was read. The cursor is
    cleared rather than guessed at, and a name nothing can date is read
    again at the next real exchange."""
    client, registry, titler = titling
    monkeypatch.setattr(titles, "TITLE_TURNS", 1)
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _named_turn(client, registry, "s1", "one")
    _named_turn(client, registry, "s1", "two")

    # the shape those events had: a label, and nothing to date it by
    for event in session.events:
        if event["type"] == "title":
            event.pop("at_seq", None)
            event.pop("turns", None)
    registry.rewind_to_event(session, _user_seqs(session)[1])
    entry = registry._manifest()["titles"]["s1"]
    assert entry["agent"] == "Name 1"
    assert "turns" not in entry and "at_seq" not in entry

    # back to an interval the replacement turn is nowhere near: it is
    # named because the name it would replace cannot be dated, not
    # because enough turns have gone by
    monkeypatch.setattr(titles, "TITLE_TURNS", 5)
    _named_turn(client, registry, "s1", "redo")
    assert registry.title_of("s1") == "Name 3"
    assert titler.previous[-1] == summaries_mod.SessionSummary("Name 1", "About Name 1")


def test_edit_keeps_a_title_it_cannot_prove_was_undone(studio):
    """No title event survives the cut. That is ambiguous — never
    named, or named before the event window — so the manifest's value
    stands rather than being wiped."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _turn(client, "s1", "one")  # the studio fixture names nothing
    registry.set_agent_title("s1", "Named long ago")

    seq = _user_seqs(session)[0]
    r = client.post("/api/sessions/s1/edit", json={"seq": seq, "message": "redo"})
    _collect_until_done(client, "s1", since=r.json()["since"] - 1)
    assert registry.title_of("s1") == "Named long ago"


def test_edit_never_rewinds_the_humans_title(titling, monkeypatch):
    """The human's title isn't a conversational fact — an edit must not
    touch it."""
    client, registry, titler = titling
    monkeypatch.setattr(titles, "TITLE_TURNS", 1)
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _named_turn(client, registry, "s1", "one")
    client.post("/api/sessions/s1/title", json={"title": "Mine"})

    seq = _user_seqs(session)[0]
    r = client.post("/api/sessions/s1/edit", json={"seq": seq, "message": "redo"})
    _collect_until_done(client, "s1", since=r.json()["since"] - 1)
    assert registry.title_of("s1") == "Mine"
    # and what the rewind put back is the GENERATED tier: a title event
    # carries their label too, and that half is not a tier
    assert registry._manifest()["titles"]["s1"]["agent"] != "Mine"
    assert titler.previous == [None, None]


def test_delete_forgets_the_title_and_birthday(studio):
    """A slug is free to be minted again once `sessions` forgets it —
    it must not come back wearing a dead session's name."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    registry.set_agent_title("s1", "Doomed")
    client.delete("/api/sessions/s1")

    manifest = registry._manifest()
    assert "s1" not in manifest["titles"]
    assert "s1" not in manifest["created"]
    # a session reborn under the same slug starts untitled
    client.post("/api/sessions", json={"name": "s1"})
    assert registry.title_of("s1") == "New session"


def test_v1_manifest_format_tolerated(tmp_path):
    (tmp_path / "sessions.json").write_text('["old-style"]')
    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    assert {
        "name": "old-style",
        "title": "New session",
        "description": None,
        "busy": False,
        "model": None,
        "delegates": 0,
        "delegate_count": 0,
        "delegates_running": 0,
    } in reborn.list()
    assert reborn.resolve("nope") is None
    reborn.close()


# -- process isolation --------------------------------------------------------------


def test_agent_sandbox_is_process_isolated_and_crash_proof(studio):
    """The default: agent code runs in a worker process of its own,
    forked from sandtrap's broker rather than from this server. Killing
    that worker (a stand-in for segfault/OOM) costs nothing but the
    moment — the server survives, and the next execution respawns and
    still sees the workspace."""
    import os
    import signal

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws

    # The worker starts on the first execution, not at open.
    assert ws.run_python("open('/kept.txt', 'w').write('x')").error is None
    proc = ws._sandbox._process  # only exists under process isolation
    assert proc.is_alive()
    os.kill(proc.pid, signal.SIGKILL)
    proc.join(timeout=5.0)

    r = ws.run_python("content = open('/kept.txt').read()")
    assert r.error is None
    assert r.namespace["content"] == "x"


def test_db_host_object_bridges_through_isolation(studio):
    """The studio's `db` is a live sqlite wrapper — under process
    isolation it must cross as an RPC proxy, not vanish as
    unpicklable."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    r = session.ws.run_python(
        "db.execute('CREATE TABLE IF NOT EXISTS t (v TEXT)')\n"
        "db.execute('INSERT INTO t VALUES (?)', ('from worker',))\n"
        "rows = db.query('SELECT v FROM t')"
    )
    assert r.error is None, r.error
    assert r.namespace["rows"] == [("from worker",)]
    # the PARENT's db saw the writes (it IS the store)
    assert session.db.query("SELECT v FROM t") == [("from worker",)]


def test_db_executemany_bulk_loads_through_isolation(studio):
    """Bulk insert is the first thing an agent does when building an
    app on uploaded data, and executemany is the sqlite3 API every
    model assumes. Without it (equal-grouse) they fall back to
    hand-escaped literal INSERT strings."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    r = session.ws.run_python(
        "db.execute('CREATE TABLE ev (make TEXT, n INTEGER)')\n"
        "rows = [('TESLA', 1), ('KIA', 2), ('FORD', 3)]\n"
        "db.executemany('INSERT INTO ev VALUES (?, ?)', rows)\n"
        "count = db.query('SELECT COUNT(*) FROM ev')[0][0]"
    )
    assert r.error is None, r.error
    assert r.namespace["count"] == 3
    assert session.db.query("SELECT n FROM ev ORDER BY n") == [(1,), (2,), (3,)]


def test_executor_factory_guard(monkeypatch):
    """Default and unrecognized values pick no custom executor (studio's
    historical LocalExecutor path). The dud/dud-vm branches import
    nontainer.executor_dud lazily, so they stay dormant until that lands."""
    monkeypatch.delenv("NONTAINER_STUDIO_EXECUTOR", raising=False)
    assert config._executor_factory() is None
    monkeypatch.setenv("NONTAINER_STUDIO_EXECUTOR", "bogus")
    assert config._executor_factory() is None


def test_vm_prewarm_noop_outside_dud_vm(monkeypatch):
    """Prewarm must never fire (or import dud) outside dud-vm mode."""
    monkeypatch.delenv("NONTAINER_STUDIO_EXECUTOR", raising=False)
    assert config.start_vm_prewarm() is None  # would raise on dud


def test_vm_warm_zero_bakes_image_without_booting(monkeypatch):
    """VM_WARM=0 skips warm VMs but still eagerly builds the image, so
    the first session open pays boot-only, never build+boot."""
    baked = []
    monkeypatch.setattr(config, "_bake_image", baked.append)
    monkeypatch.setenv("NONTAINER_STUDIO_EXECUTOR", "dud-vm")
    monkeypatch.setenv("NONTAINER_STUDIO_VM_WARM", "0")
    t = config.start_vm_prewarm()
    assert t is not None
    t.join(timeout=5)
    assert len(baked) == 1 and baked[0] == config._vm_config()


def test_vm_config_pins_host_versions():
    import importlib.metadata as md

    cfg = config._vm_config()
    assert f"pandas=={md.version('pandas')}" in cfg["packages"]
    assert all("==" in p for p in cfg["packages"])


def test_vm_config_medium_defaults_auto(monkeypatch):
    monkeypatch.delenv("NONTAINER_STUDIO_VM_MEDIUM", raising=False)
    assert config._vm_config()["medium"] == "auto"
    monkeypatch.setenv("NONTAINER_STUDIO_VM_MEDIUM", "initramfs")
    assert config._vm_config()["medium"] == "initramfs"


def test_vm_config_guest_python_matches_host_minor():
    """Pickle portability spans the interpreter, not just package
    versions — and pinned versions must have wheels for the guest's
    python (a 3.13 host against a hardcoded 3.12 guest bricks the
    image build when a pin lacks a cp312 wheel)."""
    import sys

    cfg = config._vm_config()
    assert cfg["image"] == f"python:3.{sys.version_info.minor}-slim"


def test_dud_vm_defaults_the_pool_cap(monkeypatch):
    """Studio never closes sessions, so unbounded bound-VM growth is
    the long-running failure mode; dud's pool bounds it only when
    DUD_VM_MAX_TOTAL is set. Studio defaults it; the operator wins."""
    import os

    monkeypatch.delenv("DUD_VM_MAX_TOTAL", raising=False)
    try:
        config._ensure_vm_cap()
        assert os.environ["DUD_VM_MAX_TOTAL"] == "4"
    finally:
        os.environ.pop("DUD_VM_MAX_TOTAL", None)
    monkeypatch.setenv("DUD_VM_MAX_TOTAL", "9")
    config._ensure_vm_cap()
    assert os.environ["DUD_VM_MAX_TOTAL"] == "9"


def test_executor_factory_plumbed_on_open_and_resolve(tmp_path, monkeypatch):
    """The regression this branch exists to prevent: BOTH workspace
    creation paths — session open and publish-snapshot resolve (the
    restart path) — must hand Store.open() the selected factory. A
    dropped **_ws_kwargs() would silently fall back to LocalExecutor
    and every other test would stay green."""
    from nontainer.executor import LocalExecutor

    class MarkedExecutor(LocalExecutor):
        pass

    monkeypatch.setattr(config, "_executor_factory", lambda: lambda: MarkedExecutor())
    registry = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    try:
        session = registry.create()
        assert isinstance(session.ws.runtime.executor, MarkedExecutor)
        _seed_app(session.ws)
        published = registry.publish(session.name)
        token = published["token"]
        # drop the cached snapshot so resolve takes the cold path — the
        # lazy manifest reopen a restart would take
        registry._published.pop(token, None)
        snapshot = registry.resolve(token)
        assert snapshot is not None
        assert isinstance(snapshot.runtime.executor, MarkedExecutor)
    finally:
        registry.close()


def test_dud_rung_bridges_the_db_host_object(tmp_path, monkeypatch):
    """The dud rung's version floor, enforced by exercising it.

    Every other dud test here monkeypatches the executor away, so the
    only thing that ever touched a real one was a running server — and
    the studio/nontainer/dud version triple broke there silently once
    already: nontainer 0.3 passes `allow=dud.public_methods(obj)` for
    every host object, which older duds have neither the keyword nor
    the helper for. That is a TypeError on session construction, not a
    degraded rung, and it reaches a user before it reaches CI.

    The subprocess backend, deliberately: it needs no hypervisor and no
    guest image, so it runs anywhere the extra is installed, and it
    crosses the same host-object bridge the VM rung does.
    """
    pytest.importorskip("dud", reason="the [dud] extra is optional")
    from nontainer import workspace

    monkeypatch.setenv("NONTAINER_STUDIO_EXECUTOR", "dud")
    db = session_mod.Db(tmp_path / "dbs" / "smoke.sqlite")
    ws = workspace(
        "smoke",
        store=tmp_path,
        python=sessions_mod.Registry._python_config(db),
        **config._ws_kwargs(),
    )
    try:
        r = ws.run_python(
            "db.execute('CREATE TABLE t (v TEXT)')\n"
            "db.execute('INSERT INTO t VALUES (?)', ('from guest',))\n"
            "rows = db.query('SELECT v FROM t')"
        )
        assert r.error is None, r.error
        # Rows cross the guest boundary as JSON, so they arrive as lists
        # where the in-process rung hands back sqlite3's tuples. Compare
        # the contents, not the container.
        assert [list(row) for row in r.namespace["rows"]] == [["from guest"]]
        # The write landed in the HOST's sqlite file — the bridge is to
        # the live object, not a copy that dies with the guest.
        assert db.query("SELECT v FROM t") == [("from guest",)]
    finally:
        ws.close()


def test_failed_create_rolls_back_the_reservation(tmp_path, monkeypatch):
    """create() reserves the minted slug before open(); an open that
    fails (dud not installed, an unbuildable guest image) must not
    leave a dead rail entry that 500s on every click."""
    registry = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    try:

        def doomed_open(name):
            raise RuntimeError("image build failed")

        monkeypatch.setattr(registry, "open", doomed_open)
        with pytest.raises(RuntimeError, match="image build failed"):
            registry.create()
        assert registry.known() == set()  # reservation rolled back
    finally:
        registry.close()


# -- one AppsConfig, two lifecycles -------------------------------------------


def _custom_studio(tmp_path, apps):
    registry = sessions_mod.Registry(
        model_factory=lambda *a: None, store=tmp_path, apps=apps
    )
    _fake(registry)
    return registry


def test_one_appsconfig_reaches_authoring_and_serving(tmp_path):
    """The declaration governs two lifecycles: authoring (test_app's
    interception, the agent's tool description) and serving (the CSP a
    published snapshot carries). Studio used to build one at each site
    and let both fall through to defaults, so they agreed by luck — and
    customizing either alone was an app that verifies green and breaks
    published."""
    from dataclasses import replace

    from nontainer.apps import DEFAULT_SCRIPT_HOSTS, AppsConfig

    apps = AppsConfig(script_hosts=(*DEFAULT_SCRIPT_HOSTS, "esm.corp.internal"))
    registry = _custom_studio(tmp_path, apps)
    try:
        with TestClient(server.build_app(registry)) as client:
            client.post("/api/sessions", json={"name": "s1"})
            session = registry.get("s1")

            # authoring: the runtime the agent's tools drive
            assert session.runtime.config == replace(apps, test_environment="test")
            assert registry.apps is apps

            # serving: the published snapshot's CSP derives from the
            # SAME script_hosts, not from a second, default config
            _seed_app(session.ws)
            pub = client.post("/api/sessions/s1/publish").json()
            csp = client.get(pub["url"]).headers["content-security-policy"]
            assert "https://esm.corp.internal" in csp
    finally:
        registry.close()


def test_the_default_studio_still_serves_the_library_csp(studio):
    """The shared object must not change the default policy — including
    'wasm-unsafe-eval', which a vendored library with a wasm core needs
    and which test_app cannot catch the absence of."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    pub = client.post("/api/sessions/s1/publish").json()

    csp = client.get(pub["url"]).headers["content-security-policy"]
    assert "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'" in csp
    # scripts load from the app's own origin and nowhere else
    assert "https://" not in csp.split("script-src", 1)[1].split(";", 1)[0]


# -- vendored browser libraries (the air-gap floor) ---------------------------


def test_vendored_assets_serve_to_preview_and_publish(studio):
    """plotly and tailwind come from the app's own origin, so an agent
    with no internet still gets a chart that renders."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)

    for path in ("vendor/plotly.min.js", "vendor/tailwind.js"):
        r = client.get(f"/preview/s1/{path}")
        assert r.status_code == 200, path
        assert r.headers["content-type"].startswith("text/javascript")
        assert len(r.content) > 100_000  # a real bundle, not a stub

    # ... and the same bytes survive publishing, since the router serves
    # under the same AppsConfig the session was built with
    pub = client.post("/api/sessions/s1/publish").json()
    assert client.get(f"{pub['url']}vendor/plotly.min.js").status_code == 200


def test_vendored_assets_stay_out_of_the_workspace(studio):
    """They are served, not stored: nothing enters the agent's
    filesystem, so they cost nothing in commits, forks, or a guest
    tree."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws
    _seed_app(ws)
    assert client.get("/preview/s1/vendor/plotly.min.js").status_code == 200

    assert not ws.files.fs.exists("/workspace/app/vendor")
    files = client.get("/api/sessions/s1/files").json()["files"]
    assert not any("vendor/" in f for f in files)


def test_the_agent_is_told_what_it_actually_has(studio):
    """static_assets puts the bytes in place; frontend_notes says they
    exist. A library the agent isn't told about may as well not be
    here — and nontainer's default block would name CDNs instead."""
    from nontainer.adapters.render import apps_notes

    client, registry = studio
    notes = apps_notes(registry.apps)
    assert "vendor/plotly.min.js" in notes
    assert "vendor/tailwind.js" in notes
    assert "esm.sh/preact" not in notes
    assert "cdn.jsdelivr.net/npm/plotly" not in notes
    # and the policy sentence agrees with the vendoring: no host list
    assert "ONLY from this app itself" in notes
    assert "esm.sh" not in notes


def test_the_handler_example_keeps_state_in_db(studio):
    """The example handler is the code an agent copies first, so it
    keeps state where a studio app keeps it: in `db`, which every
    published version serves over, not in `cache`, which rewinds with
    the workspace and is not published. The rules around the example
    stay nontainer's."""
    from nontainer.adapters.render import apps_notes

    client, registry = studio
    notes = apps_notes(registry.apps)
    assert 'db.query("SELECT name FROM scores' in notes
    assert "CREATE TABLE IF NOT EXISTS scores" in notes
    assert 'cache.get("scores"' not in notes
    assert "ONLY verb functions" in notes  # nontainer's rule text is intact
    # the one input it takes is validated and clamped, since this is the
    # code that gets copied
    assert 'HttpError(400, "limit must be an integer")' in notes
    assert "max(1, min(limit, 100))" in notes


def test_shipped_skills_reference_no_cdn():
    """The reference files are what the agent copies. One CDN url here
    is an app that renders for us and breaks air-gapped -- the exact
    failure vendoring exists to remove."""
    import re
    from pathlib import Path

    skills = Path(__file__).parent.parent / "skills"
    offenders = []
    for path in skills.rglob("*"):
        # A license names its own URL; nothing copies it into an app.
        if not path.is_file() or path.name == "LICENSE":
            continue
        for m in re.finditer(r"https?://[^\s\"'<>)]+", path.read_text()):
            offenders.append(f"{path.relative_to(skills)}: {m.group()}")
    assert not offenders, "external urls in shipped skills:\n" + "\n".join(offenders)


def test_vendored_stack_actually_runs_in_a_browser(studio):
    """Serving the bytes is not the claim -- rendering without a network
    is. Drives the real thing through test_app: plotly draws a trace and
    tailwind compiles a utility class, both from vendor/."""
    pytest.importorskip("playwright")

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    session.ws.files.fs.write(
        "/workspace/app/index.html",
        b"""<!doctype html>
<html><head>
  <script src="vendor/tailwind.js"></script>
  <script src="vendor/plotly.min.js"></script>
</head><body class="bg-gray-50">
<div id="chart"></div><div id="status">init</div>
<script>
Plotly.react('chart', [{x:[1,2,3], y:[2,4,8], type:'scatter'}], {})
  .then(() => { document.getElementById('status').textContent =
      'plotly ' + Plotly.version; });
</script>
</body></html>""",
    )
    session.ws.commit()

    result = session.runtime.test_app(
        [
            {"assert": "document.querySelectorAll('#chart .trace').length > 0"},
            {"read": "#status"},
            {"eval": "getComputedStyle(document.body).backgroundColor"},
        ]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)  # no chromium

    assert result.ok, result
    assert result.results[1].value == "plotly 3.7.0"  # the pinned version
    assert "249, 250, 251" in result.results[2].value  # tailwind compiled it
    assert not result.rejected  # nothing tried to reach a CDN


def test_vendored_arrow_serves_to_preview_and_publish(studio):
    """Both faces of apache-arrow are real on both lifecycles: the UMD
    file a plain page loads with a script tag, and the module the
    loader maps `apache-arrow` to."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)

    for path in ("vendor/arrow.min.js", "vendor/arrow.mjs"):
        r = client.get(f"/preview/s1/{path}")
        assert r.status_code == 200, path
        assert r.headers["content-type"].startswith("text/javascript"), path
    umd = client.get("/preview/s1/vendor/arrow.min.js").content
    assert len(umd) > 100_000  # the real build, not a stub
    assert b"tableFromIPC" in umd

    pub = client.post("/api/sessions/s1/publish").json()
    for path in ("vendor/arrow.min.js", "vendor/arrow.mjs"):
        assert client.get(f"{pub['url']}{path}").status_code == 200, path

    loader = (config.app_assets_dir() / "jsx-loader.js").read_text()
    assert '"apache-arrow": "./vendor/arrow.mjs"' in loader


ARROW_HANDLER = b"""
import pandas as pd

def get(req):
    df = pd.DataFrame({
        "year": [2023, 2023, 2024],
        "region": ["north", None, "north"],
        "revenue": [1.5, 2.0, None],
        "when": pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"]),
    })
    if req.params.get("by") == "year":
        return df.groupby("year")["revenue"].sum()
    if req.params.get("ids"):
        return pd.DataFrame({"id": [9007199254740993, 7]})
    return df
"""

# The helpers references/returns.md teaches, verbatim, so a change that
# breaks them breaks this test rather than an agent's app.
ARROW_JSX = b"""
import { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import * as ArrowModule from 'apache-arrow';
import { tableFromIPC } from 'apache-arrow';

const ARROW = 'application/vnd.apache.arrow.stream';

async function fetchTable(url) {
  const res = await fetch(url, { headers: { Accept: `${ARROW}, application/json;q=0.9` } });
  if (!res.ok) throw new Error((await res.json()).error);
  if ((res.headers.get('content-type') || '').startsWith(ARROW)) {
    return tableFromIPC(await res.arrayBuffer());
  }
  return res.json(); // JSON rows
}

const SAFE = BigInt(Number.MAX_SAFE_INTEGER);
const plain = (v) =>
  typeof v === 'bigint' ? (v <= SAFE && v >= -SAFE ? Number(v) : String(v)) : v;
const column = (table, name) => Array.from(table.getChild(name), plain);
const rows = (table) =>
  table.toArray().map((r) =>
    Object.fromEntries(Object.entries(r.toJSON()).map(([k, v]) => [k, plain(v)])));

window.arrowExports = Object.keys(ArrowModule).filter((k) => k !== 'default').sort();

function App() {
  const [out, setOut] = useState(null);
  useEffect(() => {
    (async () => {
      const byYear = await fetchTable('api/sales?by=year');
      const all = await fetchTable('api/sales');
      const ids = await fetchTable('api/sales?ids=1');
      setOut({
        years: column(byYear, 'year'),
        revenue: column(byYear, 'revenue'),
        columns: all.schema.fields.map((f) => f.name),
        when: column(all, 'when'),
        first: rows(all)[0],
        region: column(all, 'region'),
        ids: column(ids, 'id'),
      });
    })().catch((e) => setOut({ error: e.message }));
  }, []);
  return <pre id="out">{out ? JSON.stringify(out) : 'loading'}</pre>;
}

createRoot(document.getElementById('root')).render(<App />);
"""

ARROW_PLAIN_PAGE = b"""<!doctype html>
<html><head><script src="vendor/arrow.min.js"></script></head><body>
<div id="v">init</div>
<script>
fetch('api/sales?by=year', { headers: { Accept: 'application/vnd.apache.arrow.stream' } })
  .then((res) => res.arrayBuffer())
  .then((buf) => {
    const t = Arrow.tableFromIPC(buf);
    document.getElementById('v').textContent =
      t.numRows + ' rows, ' + t.getChild('revenue').get(0);
  });
</script>
</body></html>"""


def test_preview_and_publish_answer_a_table_as_arrow_when_asked(studio):
    """The preview pane and a published link both carry the negotiated
    response through: an Arrow stream with its media type and `Vary:
    Accept` for a request that asks, JSON rows for one that does not.
    The preview adds its CORS header on top, since its frame is an
    opaque origin."""
    pa = pytest.importorskip("pyarrow")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws
    _seed_app(ws)
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/api/sales.py", ARROW_HANDLER)
    ws.commit()
    pub = client.post("/api/sessions/s1/publish").json()

    arrow = "application/vnd.apache.arrow.stream"
    for base in ("/preview/s1/", pub["url"]):
        r = client.get(f"{base}api/sales?by=year", headers={"accept": arrow})
        assert r.status_code == 200, (base, r.text)
        assert r.headers["content-type"].startswith(arrow), base
        assert "accept" in r.headers["vary"].lower(), base
        table = pa.ipc.open_stream(r.content).read_all()
        assert table.to_pylist() == [
            {"year": 2023, "revenue": 3.5},
            {"year": 2024, "revenue": 0.0},
        ]
        r = client.get(f"{base}api/sales?by=year")
        assert r.json() == [
            {"year": 2023, "revenue": 3.5},
            {"year": 2024, "revenue": 0.0},
        ]
    r = client.get("/preview/s1/api/sales", headers={"accept": arrow})
    assert r.headers["access-control-allow-origin"] == "*"


def test_a_table_handler_reaches_the_page_as_arrow(studio):
    """The whole chain, end to end: a handler returns a DataFrame, the
    page asks for Arrow with its Accept header, the vendored library
    decodes the stream, and the value renders. Both spellings: the
    bare `apache-arrow` import in JSX (through the loader's map and the
    module face over the UMD file) and a plain `<script src>` page.

    The column values pin what returns.md tells an agent: int64 arrives
    as BigInt and the helper makes it a number, a timestamp iterates as
    epoch milliseconds, a null is null, and groupby's named index is a
    column."""
    pytest.importorskip("playwright")

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    fs = session.ws.files.fs
    fs.makedirs("/workspace/app/api", exist_ok=True)
    fs.write("/workspace/app/api/sales.py", ARROW_HANDLER)
    fs.write(
        "/workspace/app/index.html",
        b'<!doctype html><html><body><div id="root"></div>'
        b'<script type="module" src="vendor/jsx-loader.js" data-app="app.jsx">'
        b"</script></body></html>",
    )
    fs.write("/workspace/app/app.jsx", ARROW_JSX)
    fs.write("/workspace/app/plain.html", ARROW_PLAIN_PAGE)
    session.ws.commit()

    result = session.runtime.test_app(
        [
            {"assert": "document.querySelector('#out').textContent !== 'loading'"},
            {"read": "#out"},
            {
                "eval": "JSON.stringify([window.arrowExports, "
                "Object.keys(window.Arrow).sort()])"
            },
            {"goto": "plain.html"},
            {"assert": "document.querySelector('#v').textContent !== 'init'"},
            {"read": "#v"},
        ]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)  # no chromium

    assert result.ok, result
    out = json.loads(result.results[1].value)
    assert "error" not in out, out
    assert out["years"] == [2023, 2024]  # BigInt made plain
    assert out["revenue"] == [3.5, 0.0]
    assert out["columns"] == ["year", "region", "revenue", "when"]
    assert out["when"][0] == 1704067200000  # epoch ms for 2024-01-01
    assert out["first"] == {
        "year": 2023,
        "region": "north",
        "revenue": 1.5,
        "when": 1704067200000,
    }
    assert out["region"] == ["north", None, "north"]
    # past 2^53 a number would round (…993 to …992); the helper keeps it exact
    assert out["ids"] == ["9007199254740993", 7]

    # The module face exports every name the UMD build defines: a name
    # it missed would fail at module instantiation in someone's app.
    # eval answers with the value's repr, a quoted string here
    module_names, global_names = json.loads(ast.literal_eval(result.results[2].value))
    assert module_names == global_names

    assert result.results[5].value == "2 rows, 3.5"
    assert not result.rejected


def test_a_custom_csp_reaches_verification_not_just_serving(tmp_path, monkeypatch):
    """NONTAINER_STUDIO_CSP used to be passed to build_router only, so
    test_app verified under the DERIVED policy while the router served
    this one. An app could pass verification and be refused published --
    the divergence the single config exists to prevent."""
    monkeypatch.setenv("NONTAINER_STUDIO_CSP", "default-src 'self'; script-src 'self'")
    registry = _custom_studio(tmp_path, config.apps_config())
    try:
        with TestClient(server.build_app(registry)) as client:
            client.post("/api/sessions", json={"name": "s1"})
            session = registry.get("s1")
            _seed_app(session.ws)

            # the authoring runtime -- what test_app enforces
            assert session.runtime.config.csp == "default-src 'self'; script-src 'self'"

            # ... and the served snapshot carries the same string
            pub = client.post("/api/sessions/s1/publish").json()
            served = client.get(pub["url"]).headers["content-security-policy"]
            assert served == "default-src 'self'; script-src 'self'"
    finally:
        registry.close()


def test_csp_none_disables_it_on_both_halves(tmp_path, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_CSP", "none")
    registry = _custom_studio(tmp_path, config.apps_config())
    try:
        with TestClient(server.build_app(registry)) as client:
            client.post("/api/sessions", json={"name": "s1"})
            _seed_app(registry.get("s1").ws)
            assert registry.apps.csp == ""
            pub = client.post("/api/sessions/s1/publish").json()
            assert "content-security-policy" not in client.get(pub["url"]).headers
    finally:
        registry.close()


REFERENCE_HANDLER = b"""
ROWS = [
    {"id": 1, "category": "a", "region": "north", "year": 2020, "value": 1.0},
    {"id": 2, "category": "b", "region": "south", "year": 2021, "value": 3.0},
]


def get(req):
    category = req.params.get("category") or ""
    kept = [r for r in ROWS if not category or r["category"] == category]
    return {
        "options": {"category": ["a", "b"], "region": ["north", "south"]},
        "total": len(kept),
        "mean_value": (sum(r["value"] for r in kept) / len(kept)) if kept else None,
        "chart": {"x": [r["year"] for r in kept], "y": [r["value"] for r in kept]},
        "rows": kept,
    }
"""


def _app_guide():
    return sessions_mod.Registry._starter_files(commands=True, wsgit=False)[
        "building-apps/SKILL.md"
    ].decode()


def _reference_app(studio):
    """The reference set, copied verbatim into a session the way an agent
    would, over a stand-in for api/summary.py that needs no parquet."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write(
        "/workspace/app/index.html",
        ws.files.read("skills/building-apps/starters/dashboard/app/index.html"),
    )
    ws.files.fs.write(
        "/workspace/app/app.jsx",
        ws.files.read("skills/building-apps/starters/dashboard/app/app.jsx"),
    )
    ws.files.fs.write(
        "/workspace/app/format.js",
        ws.files.read("skills/building-apps/starters/dashboard/app/format.js"),
    )
    ws.files.fs.write("/workspace/app/api/summary.py", REFERENCE_HANDLER)
    ws.commit()
    return registry.get("s1")


def test_the_reference_app_actually_runs(studio):
    """The reference files are what an agent COPIES, so they have to work
    verbatim: the import map resolving bare specifiers, JSX compiled in
    the browser, a fetch into a real handler, a chart drawn, a filter
    that refetches, and a dialog that opens. Every failure found while
    building this stack was in exactly these seams (CJS exports, a bare
    `react-dom` import, esbuild's require shim).

    The filter step is the one that would otherwise rot silently: MUI's
    default Select is a div plus a popover, which test_app's `select`
    action cannot drive at all. The reference passes
    `SelectProps={{ native: true }}` precisely so this works, and
    nothing but driving it would notice if that were dropped."""
    pytest.importorskip("playwright")
    session = _reference_app(studio)

    result = session.runtime.test_app(
        [
            {"assert": "document.querySelectorAll('#rows tbody tr').length === 2"},
            {"assert": "document.querySelector('#total').textContent === '2'"},
            # A year is an identifier: it renders as itself, never as
            # the "2,020" a number formatter would make of it.
            {
                "assert": "document.querySelector('#rows').textContent"
                ".includes('2020') && !document.querySelector('#rows')"
                ".textContent.includes('2,020')"
            },
            # ...and the measure beside it takes the fixed width the
            # call site asked for.
            {"assert": "document.querySelector('#mean').textContent === '2.00'"},
            # Plotly drew into the ref'd Box, not into a detached node.
            {"assert": "document.querySelector('#chart .plot-container') !== null"},
            # A native <select>, so this drives the real control.
            {"select": ["#f-category", "a"]},
            {"assert": "document.querySelectorAll('#rows tbody tr').length === 1"},
            {"assert": "document.querySelector('#total').textContent === '1'"},
            # The filter is in the URL now, without a history entry, so
            # a reload or a shared link opens at this state.
            {"assert": "new URLSearchParams(location.search).get('category') === 'a'"},
            # Back and forward restore the state the address names: a
            # popstate with the filter gone puts every row back.
            {
                "eval": "history.pushState(null, '', location.pathname);"
                "dispatchEvent(new PopStateEvent('popstate')); 'popped'"
            },
            {"assert": "document.querySelectorAll('#rows tbody tr').length === 2"},
            {"select": ["#f-category", "a"]},
            {"assert": "document.querySelectorAll('#rows tbody tr').length === 1"},
            # ...and the dialog still binds the row it was opened from.
            {"click": "#open-1"},
            {"assert": "document.querySelector('.MuiDialog-root') !== null"},
            {"eval": "document.querySelector('#note').value"},
        ]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)

    assert result.ok, render_test_app(result)
    assert result.results[-1].value == "'a'"  # fetched, rendered, and bound
    assert not result.rejected  # nothing reached for a CDN


def test_the_reference_app_wears_the_shell_palette(studio):
    """The bug this closes: the reference read --app-primary and
    --app-color-scheme, and nothing in the stack set either — so the file
    an agent copies quietly rendered stock Material purple on white.
    Asserting the COMPUTED colour is the only check that would have
    caught it; the source looked correct."""
    pytest.importorskip("playwright")
    session = _reference_app(studio)

    result = session.runtime.test_app(
        [
            # The palette reached the page...
            {
                "assert": "getComputedStyle(document.documentElement)"
                ".getPropertyValue('--app-primary').trim() === '#e94560'"
            },
            # ...and the theme built from it reached MUI. rgb(), because
            # that is how a browser reports a resolved colour.
            {
                "assert": "getComputedStyle(document.querySelector('#reset'))"
                ".color === 'rgb(233, 69, 96)'"
            },
            # CssBaseline painted the shell's background, not white.
            {
                "assert": "getComputedStyle(document.body)"
                ".backgroundColor === 'rgb(26, 26, 46)'"
            },
            # And plotly is transparent rather than its default white
            # paper, which on a dark page is the most visible mismatch
            # there is.
            {
                "assert": "document.querySelector('#chart .main-svg')"
                ".style.backgroundColor === 'rgba(0, 0, 0, 0)'"
            },
        ]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)
    assert result.ok, render_test_app(result)


POSTING_PAGE = b"""<!doctype html><html><body><p id="out">...</p><script>
fetch('api/names', {method: 'POST', headers: {'content-type': 'application/json'},
  body: JSON.stringify({name: 'from the page'})})
  .then(r => r.json()).then(j => { document.getElementById('out').textContent = j.n; });
</script></body></html>"""

POSTING_HANDLER = b"""from host import db

def post(req):
    db.execute("CREATE TABLE IF NOT EXISTS names (name TEXT)")
    db.execute("INSERT INTO names VALUES (?)", (req.require("name"),))
    return {"n": db.query("SELECT COUNT(*) FROM names")[0][0]}
"""


def test_a_browser_check_bound_to_testdb_leaves_the_live_db_alone(studio):
    """Explicit local bindings and ordinary browser tests share the same test state."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    ws = session.ws
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", POSTING_PAGE)
    ws.files.fs.write("/workspace/app/api/names.py", POSTING_HANDLER)
    ws.commit()
    testdb = ws.runtime.python_config.host_objects["testdb"]
    check = [{"assert": "document.getElementById('out').textContent === '1'"}]

    result = session.runtime.test_app(check, bind={"db": "testdb"})
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)  # no chromium
    assert result.ok, render_test_app(result)
    assert result.bound == (("db", "testdb"),)
    assert testdb.query("SELECT name FROM names") == [("from the page",)]
    assert not session.db.query(
        "SELECT name FROM sqlite_master WHERE name = 'names'"
    )  # the live store never saw the table

    result = session.runtime.test_app(
        [{"assert": "document.getElementById('out').textContent === '2'"}]
    )
    assert result.ok, render_test_app(result)
    assert result.environment == "test"
    assert testdb.query("SELECT COUNT(*) FROM names") == [(2,)]
    assert not session.db.query("SELECT name FROM sqlite_master WHERE name = 'names'")


def test_testdb_resets_to_a_copy_of_the_live_db(studio):
    """A browser check wants realistic data, and an empty test store made
    seeding it a chore an agent skipped by checking against the live
    store and restoring it by hand. `testdb.reset(copy=True)` is the live
    data with none of that, through the sandbox as an agent calls it."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.db.execute("CREATE TABLE items (name TEXT)")
    session.db.executemany("INSERT INTO items VALUES (?)", [("milk",), ("eggs",)])

    r = session.ws.run_python(
        "testdb.reset(copy=True)\n"
        "testdb.execute(\"INSERT INTO items VALUES ('test row')\")\n"
        "rows = testdb.query('SELECT name FROM items ORDER BY name')"
    )
    assert r.error is None, r.error
    assert r.namespace["rows"] == [("eggs",), ("milk",), ("test row",)]
    # the copy's writes never reach the live store
    assert session.db.query("SELECT name FROM items ORDER BY name") == [
        ("eggs",),
        ("milk",),
    ]
    # and a plain reset empties the test store again
    r = session.ws.run_python(
        "testdb.reset()\n"
        "left = testdb.query(\"SELECT name FROM sqlite_master WHERE type='table'\")"
    )
    assert r.error is None and r.namespace["left"] == []


def test_the_live_db_refuses_reset(studio):
    """`reset()` exists to empty a test store; on the live one it would
    empty the app every published version serves."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.db.execute("CREATE TABLE items (name TEXT)")
    r = session.ws.run_python("db.reset()")
    assert r.error is not None and "this is the live db" in r.error
    assert session.db.query("SELECT name FROM sqlite_master WHERE type='table'")


def _jsx_app(ws, html: bytes, jsx: bytes):
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", html)
    ws.files.fs.write("/workspace/app/app.jsx", jsx)
    ws.commit()


BARE_IMPORT_JSX = b"""import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Button } from '@mui/material';

function App() {
  const [n, setN] = useState(0);
  return <Button id="b" onClick={() => setN(n + 1)}>count {n}</Button>;
}
createRoot(document.getElementById('root')).render(<App />);
"""


def test_an_agent_written_page_needs_no_import_map(studio):
    """The map is machinery an agent would otherwise have to reproduce
    in every app, and an app whose html lacks it fails on the first
    import with an error about specifiers rather than about the thing
    the agent got wrong. The loader supplies it."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _jsx_app(
        session.ws,
        b"""<html><body><div id="root"></div>
<script type="module" src="vendor/jsx-loader.js" data-app="app.jsx"></script>
</body></html>""",
        BARE_IMPORT_JSX,
    )
    result = session.runtime.test_app(
        [
            {"click": "#b"},
            {"assert": "document.querySelector('#b').textContent === 'count 1'"},
        ]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)
    assert result.ok, render_test_app(result)


def test_a_page_that_declares_its_own_map_wins(studio):
    """An agent extending the set with its own entry should win -- and
    older engines allow only one map, so injecting a second would break
    the page rather than help it."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _jsx_app(
        session.ws,
        b"""<html><head><script type="importmap">
{"imports": {"react": "./vendor/react.min.js",
             "react/jsx-runtime": "./vendor/react.min.js",
             "react-dom/client": "./vendor/react.min.js",
             "react-dom": "./vendor/react.min.js",
             "@mui/material": "./vendor/mui.min.js",
             "house/theme": "./vendor/react.min.js"}}
</script></head><body><div id="root"></div>
<script type="module" src="vendor/jsx-loader.js" data-app="app.jsx"></script>
</body></html>""",
        b"import { Fragment as HouseFragment } from 'house/theme';\n"
        b"if (!HouseFragment) throw new Error('house entry did not resolve');\n"
        + BARE_IMPORT_JSX,
    )
    result = session.runtime.test_app(
        [{"assert": "document.querySelectorAll('script[type=importmap]').length === 1"}]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)
    assert result.ok, render_test_app(result)


def test_the_vendored_react_exports_its_whole_public_surface():
    """The export list is generated from the module, not written by
    hand. Hand-listing silently omitted React 19's `use`,
    `useActionState`, `useOptimistic` and `useEffectEvent` — an app
    importing one of those failed at module instantiation, even though
    the function was sitting on the bundled React object.

    Static on purpose: it needs neither a browser nor node, so it guards
    the bundle on every run and will fail the next time React adds an
    API the generator does not pick up."""
    import re

    bundle = (
        Path(__file__).parent.parent / "nontainer_studio" / "appassets" / "react.min.js"
    ).read_text()
    match = re.search(r"export\{([^}]*)\}", bundle)
    assert match, "react.min.js exports nothing — `export *` from CJS again?"
    names = {part.split(" as ")[-1].strip() for part in match.group(1).split(",")}

    expected = {
        # hooks a model reaches for, old and new
        "useState",
        "useEffect",
        "useMemo",
        "useRef",
        "useReducer",
        "use",
        "useActionState",
        "useOptimistic",
        "useTransition",
        # composition
        "Fragment",
        "StrictMode",
        "Suspense",
        "createContext",
        "memo",
        "forwardRef",
        "lazy",
        "startTransition",
        # dom + the jsx runtime the loader compiles against
        "createRoot",
        "hydrateRoot",
        "createPortal",
        "flushSync",
        "jsx",
        "jsxs",
    }
    assert not (expected - names), f"missing from the bundle: {expected - names}"
    # A hand-list drifts DOWN; this catches that shape without pinning a
    # number that a React release would have to chase.
    assert len(names) >= 50, f"only {len(names)} exports — did the generator run?"


# -- the house theme (one palette, two frontends) -----------------------------

# app-facing property -> the shell's own custom property it copies.
# frontend/src/app.css is the source; appassets/theme.css is the copy an
# agent's app sees. The names differ on purpose (the shell stays free to
# rename its internals), which is exactly why they need pairing.
_PALETTE_PAIRS = {
    "--app-background": "--bg",
    "--app-surface": "--surface",
    "--app-surface-hover": "--surface-hover",
    "--app-border": "--border",
    "--app-text": "--text",
    "--app-text-muted": "--text-muted",
    "--app-link": "--link",
    "--app-primary": "--accent",
    "--app-secondary": "--purple",
    "--app-success": "--success",
    "--app-warning": "--warning",
    "--app-error": "--error",
}


def _root_properties(path: Path) -> dict[str, str]:
    """Custom properties declared in the FIRST `:root {...}` block."""
    import re

    block = re.search(r":root\s*\{(.*?)\}", path.read_text(), re.S)
    assert block, f"no :root block in {path}"
    return {
        name: value.strip()
        for name, value in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block.group(1))
    }


def test_the_app_palette_still_matches_the_shell():
    """A palette stated in two places and updated in one is the whole
    reason this pairing exists. theme.css is a hand-copy of the shell's
    :root block under app-facing names; nothing else would notice it
    going stale, because an app with last quarter's accent colour still
    renders perfectly."""
    root = Path(__file__).parent.parent
    shell = _root_properties(root / "frontend" / "src" / "app.css")
    app = _root_properties(root / "nontainer_studio" / "appassets" / "theme.css")

    drifted = {
        app_name: (app.get(app_name), shell.get(shell_name))
        for app_name, shell_name in _PALETTE_PAIRS.items()
        if app.get(app_name) != shell.get(shell_name)
    }
    assert not drifted, (
        "theme.css no longer matches frontend/src/app.css "
        f"(app value, shell value): {drifted}"
    )


def test_theme_assets_serve_to_preview_and_publish(studio):
    """Every file the import map points at is real on BOTH lifecycles.
    A map entry naming a file that only exists in preview would verify
    green and 404 once published — the split this config exists to
    close."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", b"<h1>hi</h1>")
    ws.commit()

    mapped = (
        "vendor/theme.css",
        "vendor/theme.js",
        "vendor/icons.min.js",
        "vendor/mui-utils.js",
        "vendor/mui.min.js",
    )
    for path in mapped:
        assert client.get(f"/preview/s1/{path}").status_code == 200, path

    pub = client.post("/api/sessions/s1/publish").json()
    for path in mapped:
        assert client.get(f"{pub['url']}{path}").status_code == 200, path


def test_the_notes_name_both_theme_spellings(studio):
    """A vendored theme the agent is never told about is a file nobody
    imports."""
    _, registry = studio
    notes = registry.apps.frontend_notes
    assert "house/theme" in notes  # the React spelling
    assert "vendor/theme.css" in notes  # the plain-DOM one


def test_the_reference_handler_survives_nulls(studio):
    """api/summary.py is a working file too, and it returns its data
    as pandas hands it over, with no casts: nulls in a string column,
    a numeric one, and an all-null mean all go out as null.

    The check is kept because the browser, not Python, is the judge: a
    bare NaN in the body would be a 200 that only fails in res.json(),
    looking fine from every angle except a rendered page."""
    pytest.importorskip("pandas")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    ws = session.ws
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.makedirs("/workspace/app/data", exist_ok=True)
    ws.run_python(
        "import pandas as pd\n"
        'pd.DataFrame({"category": ["a", "b", None],\n'
        '              "region": ["north", None, "south"],\n'
        '              "year": [2020, 2021, 2022],\n'
        '              "value": [1.0, None, None]}\n'
        ').to_parquet("/workspace/app/data/records.parquet")\n'
    )
    ws.files.fs.write(
        "/workspace/app/api/summary.py",
        ws.files.read("skills/building-apps/starters/dashboard/app/api/summary.py"),
    )

    response = session.runtime.dispatch(nt_request("GET", "/api/summary"))
    assert response.status == 200, response.text

    # parse_constant, because Python's json.loads ACCEPTS bare NaN and
    # the browser's JSON.parse does not. A plain json.loads here would
    # sail straight past the very thing this test exists to catch.
    def reject(constant):
        raise AssertionError(f"response carries a bare {constant} — not JSON")

    body = json.loads(response.text, parse_constant=reject)
    assert body["rows"][2]["category"] is None
    assert body["rows"][1]["region"] is None
    assert body["rows"][1]["value"] is None
    # the named index is the rows' stable key
    assert [row["id"] for row in body["rows"]] == [0, 1, 2]

    # Rows exist but every value is null, so the mean is NaN: an
    # `if df.empty` guard does not see this case, and it goes out as
    # null by itself, the same "nothing to average" as an empty result.
    response = session.runtime.dispatch(nt_request("GET", "/api/summary?region=south"))
    assert response.status == 200, response.text
    body = json.loads(response.text, parse_constant=reject)
    assert body["total"] == 1
    assert body["mean_value"] is None


# -- the MUI bundle's declared surface ----------------------------------------


def _module_exports(path: Path) -> set[str]:
    names: set[str] = set()
    for group in re.findall(r"export\{([^}]*)\}", path.read_text()):
        for part in group.split(","):
            names.add(part.split(" as ")[-1].strip())
    return names


def test_the_skill_lists_exactly_the_icons_that_exist():
    """Curating the icon set is what keeps it at 14 KB instead of 4.3 MB,
    and the cost is that a name outside the set fails. So the list is
    part of the contract: the skill's vendor listing prints it, the
    skill sends icon questions there, and an agent picks from it rather
    than from memory. A list that drifts from the bundle is worse than
    no list — it would send the agent at a name that isn't there, with
    the skill's own authority behind it."""
    root = Path(__file__).parent.parent
    bundled = _module_exports(root / "nontainer_studio" / "appassets" / "icons.min.js")
    files = sessions_mod.Registry._starter_files(commands=True, wsgit=False)
    vendor = files["building-apps/host/references/vendor.md"].decode()
    skill = files["building-apps/SKILL.md"].decode()
    assert "only the names in `host/references/vendor.md`" in skill

    block = re.search(r"```\n(Add ArrowBack.*?)\n```", vendor, re.S)
    assert block, "the icon manifest is gone from references/vendor.md"
    listed = set(block.group(1).split())

    assert listed == bundled, (
        f"only in the skill: {sorted(listed - bundled)}; "
        f"only in the bundle: {sorted(bundled - listed)}"
    )


def test_the_icon_bundle_needs_only_what_the_import_map_answers():
    """icons.min.js is built with @mui/material/utils external so there
    stays ONE MUI instance. If an icons upgrade started importing a
    second subpath, the import map would not resolve it and every app
    using an icon would die on a specifier error — after verifying
    green here, because nothing else looks at this seam."""
    assets = Path(__file__).parent.parent / "nontainer_studio" / "appassets"
    needed = set(
        re.findall(r'from"([^"./][^"]*)"', (assets / "icons.min.js").read_text())
    )
    loader = (assets / "jsx-loader.js").read_text()
    answered = set(re.findall(r'"([^"]+)":\s*"\./vendor/', loader))
    # react/jsx-runtime is in the map; @mui/material/utils must be too.
    assert needed <= answered, f"unmapped specifiers: {sorted(needed - answered)}"
    assert "@mui/material/utils" in needed  # the shim is load-bearing, not vestigial


def test_the_grid_shares_one_mui_instance(studio):
    """The reason the grid is in mui.min.js rather than its own bundle.
    A second copy of MUI carries a second @mui/private-theming context,
    so <ThemeProvider> would theme everything EXCEPT the grid — which
    looks like a styling bug, not a bundling one. Asserting a themed
    colour inside the grid is what distinguishes the two."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _jsx_app(
        session.ws,
        b"""<html><body><div id="root"></div>
<script type="module" src="vendor/jsx-loader.js" data-app="app.jsx"></script>
</body></html>""",
        b"""import { createRoot } from 'react-dom/client';
import { Box, CssBaseline, ThemeProvider } from '@mui/material';
import { DataGrid } from '@mui/x-data-grid';
import { Delete, Search } from '@mui/icons-material';
import theme from 'house/theme';

const rows = [{ id: 1, name: 'a' }, { id: 2, name: 'b' }];
const columns = [{ field: 'name', headerName: 'name', width: 120 }];

createRoot(document.getElementById('root')).render(
  <ThemeProvider theme={theme}>
    <CssBaseline />
    <Box id="icons"><Delete /><Search /></Box>
    <Box sx={{ height: 300 }}><DataGrid rows={rows} columns={columns} /></Box>
  </ThemeProvider>,
);
""",
    )
    result = session.runtime.test_app(
        [
            {"assert": "document.querySelectorAll('#icons svg').length === 2"},
            {"assert": "document.querySelectorAll('.MuiDataGrid-row').length === 2"},
            # The grid resolved OUR theme rather than a default of its
            # own. Both values are chosen because stock MUI disagrees:
            # its dark text.primary is #fff (ours is --app-text) and its
            # shape.borderRadius is 4 (ours is 8). A second MUI instance
            # would render legibly here and fail both.
            {
                "assert": "getComputedStyle(document.querySelector('.MuiDataGrid-root'))"
                ".color === 'rgb(224, 224, 224)'"
            },
            {
                "assert": "getComputedStyle(document.querySelector('.MuiDataGrid-root'))"
                ".borderRadius === '8px'"
            },
        ]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)
    assert result.ok, render_test_app(result)


def test_the_reference_handler_survives_a_null_year(studio):
    """`year` looks like a safe int right up until a sampled row is
    missing one. groupby drops the null key silently, so the chart
    never shows it, while the table's rows carry it. The row goes out
    with year null and the rest of the sample still reads as years."""
    pytest.importorskip("pandas")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    ws = session.ws
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.makedirs("/workspace/app/data", exist_ok=True)
    ws.run_python(
        "import pandas as pd\n"
        'pd.DataFrame({"category": ["a", "b"], "region": ["north", "south"],\n'
        '              "year": [2020, None], "value": [1.0, 3.0]}\n'
        ').to_parquet("/workspace/app/data/records.parquet")\n'
    )
    ws.files.fs.write(
        "/workspace/app/api/summary.py",
        ws.files.read("skills/building-apps/starters/dashboard/app/api/summary.py"),
    )

    response = session.runtime.dispatch(nt_request("GET", "/api/summary"))
    assert response.status == 200, response.text
    body = json.loads(response.text)
    assert body["rows"][1]["year"] is None
    assert body["rows"][0]["year"] == 2020  # a real year still casts to int


def _terminal(client, session: str, command: str) -> str:
    """One terminal command, run the way the agent runs one: a scripted
    turn through agno and WorkspaceTools, not a direct call into the
    runtime. What comes back is the tool result the model would read."""
    events = _run(
        client,
        session,
        f"!tool terminal {json.dumps({'command': command})}\n!text ran it",
    )
    return next(e for e in events if e["type"] == "tool_end")["result"]


def test_services_across_studio_turns(scripted, monkeypatch):
    """A real terminal turn on each adapter, with nested live and test writes."""
    monkeypatch.setenv("NONTAINER_STUDIO_COMMONS", "on")
    client, registry = scripted
    for name in ("calendar", "staffing", "dashboard"):
        assert client.post("/api/sessions", json={"name": name}).status_code == 200
    calendar, staffing, dashboard = (
        registry.get(n) for n in ("calendar", "staffing", "dashboard")
    )
    for owner in (calendar, staffing):
        prefix = f"shared/{owner.name}"
        owner.ws.files.write(f"{prefix}/ABOUT.md", owner.name)
        owner.ws.files.write(
            f"{prefix}/service.toml",
            '[service]\nroutes=["POST /api/book", "GET /api/book"]',
        )
    calendar.ws.files.write(
        "app/api/book.py",
        """from host import db
def get(req):
    db.execute("CREATE TABLE IF NOT EXISTS bookings(title)")
    return [row[0] for row in db.query("SELECT title FROM bookings ORDER BY rowid")]
def post(req):
    get(req)
    db.execute("INSERT INTO bookings VALUES (?)",(req.require("title"),))
    return get(req)
""",
    )
    calendar.ws.commit()
    staffing.ws.files.write(
        "app/api/book.py",
        """from host import services
def get(req):
    return services.get("cal","/api/book")
def post(req):
    return services.post("cal","/api/book",{"title":req.require("title")})
""",
    )
    assert staffing.ws.terminal("ws-service use calendar --as cal")
    staffing.ws.commit()
    dashboard.ws.files.write(
        "app/api/book.py",
        staffing.ws.files.read("app/api/book.py").replace(b'"cal"', b'"staff"'),
    )
    dashboard.ws.commit()

    def run(command):
        return _terminal(client, "dashboard", command)

    run("ws-service use staffing --as staff")
    assert dashboard.ws.files.exists("ws-services.toml")
    live = 'ws-curl -X POST --json \'{"title":"Ada"}\' "$APP_ORIGIN/api/book"'
    assert "Ada" in run(live)
    assert calendar.db.query("SELECT * FROM bookings") == [("Ada",)]
    run("ws-env reset test --copy-live")
    trial = live.replace("ws-curl", "ws-curl --env test").replace("Ada", "Eve")
    result = run(trial)
    assert "Ada" in result and "Eve" in result, result
    assert calendar.db.query("SELECT * FROM bookings") == [("Ada",)]
    assert "Eve" in run('ws-curl --env test "$APP_ORIGIN/api/book"')
    assert "Eve" not in run('ws-curl "$APP_ORIGIN/api/book"')
    run("ws-env reset test")
    assert "[]" in run('ws-curl --env test "$APP_ORIGIN/api/book"')
    assert "dashboard" in _terminal(client, "staffing", "ws-service consumers staffing")
    calendar.ws.files.write(
        "shared/calendar/service.toml", '[service]\nroutes=["GET /api/book"]'
    )
    calendar.ws.commit()
    assert "Ada" not in run(live)
    assert calendar.db.query("SELECT * FROM bookings") == [("Ada",)]


@pytest.mark.parametrize("use_next", [False, True])
def test_scheduled_app_in_a_terminal_call(scripted, monkeypatch, use_next):
    """The simulation sees the active call's staged tree and the session testdb."""
    command = "ws-app-cron test catalog 2030-01-02T02:00Z"
    if use_next:
        monkeypatch.setattr("nontainer.apps.simulation.time", lambda: 1893542400)
        command = "ws-app-cron next catalog -n 1 && ws-app-cron test catalog --next"
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    testdb = session.ws.runtime.python_config.host_objects["testdb"]
    testdb.execute("CREATE TABLE catalog(title TEXT, added_day TEXT)")
    testdb.execute("INSERT INTO catalog VALUES ('Paper', '2030-01-01')")
    refs = "/workspace/skills/building-apps/starters/catalog/app/api"
    output = _terminal(
        client,
        "s1",
        f"mkdir -p app/api && cp {refs}/_cron.py app/api/_cron.py && "
        f"cp {refs}/_rollup.py app/api/_rollup.py && "
        f"{command}",
    )
    if use_next:
        assert "2030-01-02T02:00:00Z" in output and "draft (test)" in output
    assert "POST _rollup (test) 200" in output, output
    assert testdb.query("SELECT * FROM catalog_daily") == [("2030-01-01", 1)]
    assert not session.db.query("SELECT * FROM sqlite_master")


def test_seed_example_only_writes_to_testdb(studio):
    _, registry = studio
    session = registry.open("seed")
    ws = session.ws
    guide_root = "skills/building-apps"
    ws.files.write(
        "app/api/scores.py",
        ws.files.read(f"{guide_root}/starters/scores/app/api/scores.py"),
    )
    guide = ws.files.read(f"{guide_root}/host/references/database.md").decode()
    sample = guide.split("**Seed through", 1)[1].split("```sh", 1)[1].split("```", 1)[0]
    result = ws.terminal(sample)
    assert result.exit_code == 0 and "Ada" in result.stdout, result
    assert not session.db.query("SELECT name FROM sqlite_master WHERE name='scores'")


def test_dashboard_example_never_replaces_an_existing_dataset(studio):
    _, registry = studio
    ws = registry.open("existing-data").ws
    guide = ws.files.read("skills/building-apps/SKILL.md").decode()
    (command,) = re.findall(r"^cp -r .+$", guide, re.M)
    assert ws.terminal(command).exit_code == 0
    path = "app/data/records.parquet"
    ws.files.write(path, b"existing data")
    assert ws.terminal("python tests/seed_dashboard.py")
    # The sample assertions cannot pass against this file. They must fail
    # rather than making the example pass by overwriting the user's input.
    result = ws.terminal("ws-pytest -v")
    assert result.exit_code != 0
    assert ws.files.read(path) == b"existing data"


def test_scores_starter_runs_against_test_store(studio):
    _, registry = studio
    session = registry.open("scores")
    ws = session.ws
    about = ws.files.read("skills/building-apps/starters/scores/ABOUT.md").decode()
    (command,) = re.findall(r"^cp -r .+$", about, re.M)
    result = ws.terminal(command)
    assert result.exit_code == 0, result
    checks = ws.terminal("ws-pytest -v")
    assert checks.exit_code == 0 and "5 passed" in checks.stdout, checks
    assert not session.db.query("SELECT name FROM sqlite_master WHERE name='scores'")


def test_the_reference_tests_pass_against_the_reference_app(scripted):
    """Run the generated copy command, then exercise the copied dashboard."""
    pytest.importorskip("pandas")
    pytest.importorskip("playwright")
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws
    guide = ws.files.read("skills/building-apps/SKILL.md").decode()
    (command,) = re.findall(r"^cp -r .+$", guide, re.M)
    result = ws.terminal(command)
    assert result.exit_code == 0, result
    assert ws.files.exists("README.md")
    assert not ws.files.exists("app/api/scores.py")

    assert ws.terminal("python tests/seed_dashboard.py")
    pytest_out = _terminal(client, "s1", "ws-pytest -v")
    assert "3 passed" in pytest_out, pytest_out
    assert "failed" not in pytest_out, pytest_out
    # A mounted starter's tests should not produce misplaced-test warnings.
    assert "building-apps/" not in pytest_out, pytest_out

    vitest_out = _terminal(client, "s1", "ws-vitest --reporter=verbose")
    if "unavailable" in vitest_out or "playwright install" in vitest_out:
        pytest.skip(vitest_out)
    assert "19 passed" in vitest_out, vitest_out
    assert "building-apps/" not in vitest_out, vitest_out
    assert "tests/format.test.js" in vitest_out, vitest_out
    result = registry.get("s1").runtime.test_app(
        [
            {"assert": "document.querySelector('#total').textContent === '4'"},
            {"assert": "document.querySelector('#chart .plot-container') !== null"},
            {"select": ["#f-category", "a"]},
            {"assert": "document.querySelectorAll('#rows tbody tr').length === 2"},
        ]
    )
    assert result.ok, render_test_app(result)


def test_the_loader_does_not_mistake_another_stylesheet_for_the_house_one(studio):
    """The skip-if-already-linked check matches the house stylesheet by
    URL, not by the substring "theme.css". An app that links its own
    `custom-theme.css` would otherwise never receive vendor/theme.css,
    and the failure is SILENT: theme.js reads every --app-* property as
    "" and quietly hands back a stock MUI theme."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    session.ws.files.fs.write(
        "/workspace/app/custom-theme.css", b".mine { color: red }\n"
    )
    _jsx_app(
        session.ws,
        b"""<html><head>
<link rel="stylesheet" href="custom-theme.css" />
</head><body><div id="root"></div>
<script type="module" src="vendor/jsx-loader.js" data-app="app.jsx"></script>
</body></html>""",
        b"""import { createRoot } from 'react-dom/client';
import { Button, CssBaseline, ThemeProvider } from '@mui/material';
import theme from 'house/theme';
createRoot(document.getElementById('root')).render(
  <ThemeProvider theme={theme}><CssBaseline />
    <Button id="b">hi</Button>
  </ThemeProvider>);
""",
    )
    result = session.runtime.test_app(
        [
            # both stylesheets present: the app's own AND ours
            {
                "assert": """document.querySelectorAll(
                    "link[href$='theme.css']").length === 2"""
            },
            {
                "assert": "getComputedStyle(document.documentElement)"
                ".getPropertyValue('--app-primary').trim() === '#e94560'"
            },
            # stock MUI would be rgb(144, 202, 249) here
            {
                "assert": "getComputedStyle(document.querySelector('#b'))"
                ".color === 'rgb(233, 69, 96)'"
            },
        ]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)
    assert result.ok, render_test_app(result)


def test_the_house_theme_survives_a_missing_stylesheet(studio):
    """Missing colours should cost the house look, not the app.

    createTheme does NOT treat an explicit `undefined` as "use your
    default" — it throws "Cannot read properties of undefined (reading
    'type')" from inside library code and renders nothing. So theme.js
    omits absent properties rather than passing them, and this drives
    that path through the real module: a reader that finds nothing is
    exactly what an app gets when theme.css never arrived."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _jsx_app(
        session.ws,
        b"""<html><body><div id="root"></div>
<script type="module" src="vendor/jsx-loader.js" data-app="app.jsx"></script>
</body></html>""",
        b"""import { createRoot } from 'react-dom/client';
import { Button, CssBaseline, ThemeProvider } from '@mui/material';
import { createHouseTheme } from 'house/theme';

const bare = createHouseTheme(() => undefined);
createRoot(document.getElementById('root')).render(
  <ThemeProvider theme={bare}><CssBaseline />
    <Button id="b">hi</Button>
  </ThemeProvider>);
""",
    )
    result = session.runtime.test_app(
        [
            {"assert": "document.querySelector('#b') !== null"},
            # Stock MUI dark primary, i.e. it really did fall back
            # rather than somehow still finding our palette.
            {
                "assert": "getComputedStyle(document.querySelector('#b'))"
                ".color === 'rgb(144, 202, 249)'"
            },
        ]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)
    assert result.ok, render_test_app(result)


def test_fork_holds_the_turn_lock_and_lets_go_after(scripted, monkeypatch):
    """The busy check is a reservation, not a snapshot: the session's
    turn lock is held for the whole fork, so a chat request that arrives
    mid-fork waits rather than committing under it."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    _run(client, "s1", _script("/workspace/a.txt", "A", "wrote a"))

    seen = {}
    original = type(session.ws).fork

    def spying_fork(ws, name, **kw):
        if ws is session.ws:
            seen["locked_during_fork"] = session.turn_lock.locked()
        return original(ws, name, **kw)

    monkeypatch.setattr(type(session.ws), "fork", spying_fork)
    child = registry.fork(session)
    assert seen["locked_during_fork"] is True
    assert not session.busy
    assert not child.busy


def test_python_config_drops_the_isolation_knob_on_a_dud_rung(tmp_path, monkeypatch):
    """The knob is the in-process sandbox's; a dud rung either exceeds
    it (a VM) or refuses it (subprocess), so the studio does not ask."""
    monkeypatch.setenv("NONTAINER_STUDIO_ISOLATION", "process")
    db = session_mod.Db(tmp_path / "dbs" / "x.sqlite")
    assert sessions_mod.Registry._python_config(db).isolation == "process"
    monkeypatch.setenv("NONTAINER_STUDIO_EXECUTOR", "dud")
    assert sessions_mod.Registry._python_config(db).isolation == "none"
    monkeypatch.setenv("NONTAINER_STUDIO_EXECUTOR", "dud-vm")
    assert sessions_mod.Registry._python_config(db).isolation == "none"


# -- delegates: the rail's listing, and the sweep on a timer -----------------


def _delegate(registry, parent="boss", child="boss.scout"):
    """A delegate that has finished: asked for, answered and released,
    as the runner leaves one. The answer was the ask's result, so
    nothing waits to be read."""
    answer = registry.open(parent).delegates.ask(
        "have a look", name=child.rpartition(".")[2], wait=True
    )
    assert answer.branch == child, answer
    return child


def test_the_route_lists_what_a_session_delegated(studio):
    """The rail's ⑂ badge counts what a turn would deliver; this is the
    listing behind it, which is everything the session forked."""
    client, registry = studio
    child = _delegate(registry)

    rows = client.get("/api/sessions/boss/delegates").json()["delegates"]

    assert [r["name"] for r in rows] == [child]
    assert rows[0]["pinned"] is False
    assert rows[0]["touched"] > 0
    # and the rail row says there is something to list
    row = next(r for r in client.get("/api/sessions").json()["sessions"])
    assert (row["name"], row["delegate_count"]) == ("boss", 1)


def test_a_swept_delegates_name_will_not_open(studio):
    """`open` is create-or-return, and for a delegate whose branch the
    sweep took, creating is the one wrong answer: the record still says
    whose delegate it was, and what would open is a blank session
    wearing the name of work that is gone."""
    client, registry = studio
    child = _delegate(registry)
    registry._store.delete(child, min_age=0)

    with pytest.raises(session_mod.SweptSessionError) as raised:
        registry.open(child)
    assert child in str(raised.value) and "boss" in str(raised.value)
    assert registry.get(child) is None  # and nothing was minted on the way


def test_opening_a_swept_delegate_through_the_route_is_a_409(studio):
    """The drill-down disables the click; every other client gets the
    same refusal with the reason in it."""
    client, registry = studio
    child = _delegate(registry)
    registry._store.delete(child, min_age=0)

    opened = client.post("/api/sessions", json={"name": child})
    assert opened.status_code == 409 and "swept" in opened.json()["error"]
    # a reload aimed at one lands on the lazy-open path, same answer
    assert client.get(f"/api/sessions/{child}").status_code == 409
    # an ordinary unknown name still mints a session
    assert client.post("/api/sessions", json={"name": "fresh"}).status_code == 200


def test_pinning_a_delegate_through_the_route_pins_its_job(studio):
    """The pin is the child's record in its parent's call table, which
    the sweep reads and the agent's job list shows; `{"pinned": false}`
    takes it back."""
    client, registry = studio
    child = _delegate(registry)

    pinned = client.post(f"/api/sessions/boss/delegates/{child}/pin", json={})
    assert pinned.json()["delegate"]["pinned"] is True
    assert registry.child_record("boss", child).pinned is True
    assert registry.get("boss").delegates.list()[0].pinned is True

    freed = client.post(
        f"/api/sessions/boss/delegates/{child}/pin", json={"pinned": False}
    )
    assert freed.json()["delegate"]["pinned"] is False
    assert registry.child_record("boss", child).pinned is False


def test_pinning_a_delegate_of_another_session_is_a_404(studio):
    client, registry = studio
    child = _delegate(registry)
    registry.open("other")

    res = client.post(f"/api/sessions/other/delegates/{child}/pin", json={})

    assert res.status_code == 404
    assert child in res.json()["error"]
    assert client.get("/api/sessions/other/delegates").json()["delegates"] == []


# -- the drill-down: a delegate opens, and opens read-only -------------------

# Every verb that would DRIVE a session's turns. The parent agent writes
# a delegate's prompts; a human's landing in the middle would rewrite a
# transcript the parent is still reading.
DRIVING = [
    ("chat", {"json": {"message": "do it"}}),
    ("edit", {"json": {"message": "do it", "seq": 0}}),
    ("restore", {"json": {"seq": 0}}),
    ("model", {"json": {"model": "dummy"}}),
    ("title", {"json": {"title": "mine"}}),
    ("upload?name=n.txt", {"content": b"hi"}),
    # publishing commits the delegate's open work and puts a version
    # behind a public URL — as much a turn's doing as a turn is
    ("publish", {"json": {}}),
]


def _wait_for_delegate(client, child: str, status: str, timeout: float = 20) -> dict:
    """The child's row once it reads ``status``. Polls through 404: the
    runner opens the delegate on a worker thread, so the name exists a
    beat after the ask returns."""
    deadline = time.monotonic() + timeout
    seen: object = None
    while time.monotonic() < deadline:
        res = client.get(f"/api/sessions/{child}")
        if res.status_code == 200:
            seen = res.json()["delegate"]
            if seen is not None and seen["status"] == status:
                return seen
        time.sleep(0.05)
    raise AssertionError(f"{child} never read {status!r} (last: {seen})")


def test_the_session_route_says_whose_delegate_this_is(studio):
    """A delegate has no rail row, so a shell that lands on its name has
    only the name — this is the request that tells it the rest."""
    client, registry = studio
    child = _delegate(registry)

    info = client.get(f"/api/sessions/{child}").json()

    assert info["name"] == child
    assert info["title"] and info["busy"] is False
    assert info["delegate"]["parent"] == "boss"
    assert info["delegate"]["status"] == "answered"
    assert info["delegate"]["pinned"] is False
    assert info["delegate"]["touched"] > 0
    # an ordinary session is nobody's
    assert client.get("/api/sessions/boss").json()["delegate"] is None
    assert client.get("/api/sessions/nobody").status_code == 404


def test_a_human_cannot_drive_a_delegate(studio):
    client, registry = studio
    child = _delegate(registry)
    refusal = f"{child} is a delegate of boss: the parent drives it"

    for verb, kw in DRIVING:
        res = client.post(f"/api/sessions/{child}/{verb}", **kw)
        assert res.status_code == 409, verb
        assert res.json()["error"] == refusal, verb

    # reading is the whole point of opening one
    assert client.get(f"/api/sessions/{child}/events?wait=0").status_code == 200
    assert client.get(f"/api/sessions/{child}/files").status_code == 200
    assert client.get(f"/api/sessions/{child}/delegates").status_code == 200
    # and forking it is how you take the branch as your own session
    taken = client.post(f"/api/sessions/{child}/fork", json={})
    assert taken.status_code == 200
    assert registry.parent_of(taken.json()["name"]) is None


def test_an_ordinary_session_still_takes_every_verb(studio):
    """The refusal is about the delegates record, not about the routes:
    a session nobody forked answers each of them for itself."""
    client, _ = studio
    client.post("/api/sessions", json={"name": "plain"})

    assert (
        client.post("/api/sessions/plain/title", json={"title": "mine"}).status_code
        == 200
    )
    assert (
        client.post("/api/sessions/plain/upload?name=n.txt", content=b"hi").status_code
        == 200
    )
    # these say no for their own reasons — nothing to edit, nothing to
    # restore to, no model named — which is the point: the refusal is
    # not what answered
    for verb, kw in (
        ("edit", {"json": {"message": "x", "seq": 0}}),
        ("restore", {"json": {"seq": 0}}),
        ("model", {"json": {}}),
    ):
        assert client.post(f"/api/sessions/plain/{verb}", **kw).status_code == 400, verb
    assert (
        client.post("/api/sessions/plain/chat", json={"message": "go"}).status_code
        == 200
    )


def test_an_ordinary_session_still_publishes(studio):
    """The other half of the publish refusal: the route is not broken,
    it is scoped."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "plain"})
    _seed_app(registry.get("plain").ws)

    made = client.post("/api/sessions/plain/publish", json={})

    assert made.status_code == 200
    assert made.json()["url"].startswith("/apps/")


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_the_session_route_follows_a_running_delegate(tmp_path):
    """A delegate's status is its parent's job table's, and nothing
    about it lands on the delegate's own event feed — so the row has to
    be askable again rather than read once."""
    gate = threading.Event()
    registry = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    registry._build_agent = lambda name, *a, **k: (
        FakeAgent() if name == "boss" else GatedAgent(gate)
    )
    try:
        with TestClient(server.build_app(registry)) as client:
            parent = registry.open("boss")
            job = parent.delegates.ask("go and look")

            running = _wait_for_delegate(client, job.name, "running")
            assert running["parent"] == "boss" and running["known"] is True

            gate.set()
            answered = _wait_for_delegate(client, job.name, "answered")
            assert answered["known"] is True
    finally:
        gate.set()
        registry.close()


def test_a_delegate_has_delegates_of_its_own(studio):
    """Delegation nests and so does the listing: the record is keyed on
    whoever forked, not on the sessions the rail happens to show."""
    client, registry = studio
    _delegate(registry)
    grandchild = _delegate(registry, parent="boss.scout", child="boss.scout.finch")

    rows = client.get("/api/sessions/boss.scout/delegates").json()["delegates"]

    assert [r["name"] for r in rows] == [grandchild]
    # each level names its own parent, which is what the breadcrumb walks
    info = client.get(f"/api/sessions/{grandchild}").json()
    assert info["delegate"]["parent"] == "boss.scout"
    assert client.get(f"/api/sessions/{grandchild}/delegates").json()["delegates"] == []


def test_opening_a_delegate_after_a_restart_leaves_it_one(tmp_path):
    """The record is what says a session is somebody's delegate, and the
    parent's stored call table what became of it. The shell's
    create-or-resume POST opens the name like any other — and must not
    promote it."""
    registry = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(registry)
    try:
        with TestClient(server.build_app(registry)):
            child = _delegate(registry)
    finally:
        registry.close()

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    _fake(reborn)
    try:
        with TestClient(server.build_app(reborn)) as client:
            assert client.post("/api/sessions", json={"name": child}).status_code == 200
            info = client.get(f"/api/sessions/{child}").json()["delegate"]
            assert (info["name"], info["parent"]) == (child, "boss")
            assert info["status"] == "answered" and info["known"] is True
            assert info["pinned"] is False and info["delivered"] is True
            # the parent's call table is stored, so its run is still known
            assert info["task"] == "have a look"
            assert info["started"] and info["finished"]
            assert info["expires"] == pytest.approx(
                info["touched"] + reborn.delegate_ttl
            )
            assert [
                r["name"] for r in client.get("/api/sessions").json()["sessions"]
            ] == ["boss"]
            assert (
                client.post(
                    f"/api/sessions/{child}/chat", json={"message": "x"}
                ).status_code
                == 409
            )
    finally:
        reborn.close()


def test_the_server_sweeps_on_a_timer(tmp_path, monkeypatch):
    """Retention is a verb somebody schedules, and the server is what
    schedules it while the studio is up: the registry sweeps once at
    open, and this loop from then on."""
    monkeypatch.setattr(server, "DELEGATE_SWEEP_EVERY", 0.05)
    registry = sessions_mod.Registry(
        model_factory=lambda *a: None, store=tmp_path, delegate_ttl=1e-9
    )
    _fake(registry)
    try:
        # The delegate is made before the server starts its timer: with
        # a TTL this short, a pass that lands while the ask waits on its
        # answer takes the branch before the ask can read it.
        child = _delegate(registry)
        with TestClient(server.build_app(registry)):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if child not in registry._store.sessions():
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("the timer never swept")
        assert registry._manifest()["delegates"] == {}
    finally:
        registry.close()


def test_no_ttl_no_timer(tmp_path, monkeypatch):
    """`0` is retention off. Nothing is scheduled, so a delegate nobody
    has touched since the store was made is still there."""
    monkeypatch.setattr(server, "DELEGATE_SWEEP_EVERY", 0.05)
    registry = sessions_mod.Registry(
        model_factory=lambda *a: None, store=tmp_path, delegate_ttl=0
    )
    _fake(registry)
    try:
        with TestClient(server.build_app(registry)):
            child = _delegate(registry)
            time.sleep(0.3)
            assert child in registry._store.sessions()
    finally:
        registry.close()


def test_the_skill_defines_done_and_ships_the_readme_reference():
    files = sessions_mod.Registry._starter_files(commands=True, wsgit=False)
    skill = files["building-apps/SKILL.md"].decode()
    assert "Headless jobs skip page checks" in skill
    assert "explain skipped checks" in skill
    for word in ("test_app", "ws-pytest -v", "ws-vitest", "README.md"):
        assert word in skill
    assert "cp -r skills/building-apps/starters/dashboard/README.md" in skill
    readme = files["building-apps/starters/dashboard/README.md"].decode()
    for section in (
        "## What it does",
        "## Data",
        "## Endpoints",
        "## Tests",
        "## Decisions",
    ):
        assert section in readme


def test_the_rules_that_bite_are_where_a_delegate_reads():
    """Agents read the skill with `head`: delegates took its first 60 to
    100 lines, parents 200 or all of it. Rules placed past that went
    unread in live runs (an agent reached for `node`, another left test
    rows in the live db), so the ones that cost turns sit in the first
    hundred lines, and the page stays short enough to read whole."""
    files = sessions_mod.Registry._starter_files(commands=True, wsgit=False)
    skill = files["building-apps/SKILL.md"].decode()
    lines = skill.splitlines()
    head = "\n".join(lines[:100])
    for rule in (
        "skills/building-apps/starters/dashboard/app",
        "house/theme",
        "@mui/icons-material",
        "ONE `.jsx` file",
        "native: true",
        "Define `get(req)`",
        'req.require("n", int)',
        "For portable backend imports",
        "`app/api/_shared.py`",
        "request and publication rules",
        "`db` is LIVE",
        "never under `app/`",
        "There is no `node`",
        "testdb",
        "Read the traceback on stderr for a 500",
        "ws-curl",
    ):
        assert rule in head, f"{rule!r} is not in the first 100 lines"
    assert len(lines) <= 160, f"SKILL.md is {len(lines)} lines"
    for path in (
        "host/references/frontend.md",
        "host/references/database.md",
        "references/handlers.md",
        "references/testing.md",
        "references/debugging.md",
    ):
        assert path in skill
        assert f"building-apps/{path}" in files
    handlers = files["building-apps/references/handlers.md"].decode()
    assert "an installed library outside the app tree" in handlers


def test_invalid_app_extensions_leave_other_skills_mounted(tmp_path, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_SKILLS", str(tmp_path))
    (tmp_path / "building-apps/base").mkdir(parents=True)
    (tmp_path / "other").mkdir()
    (tmp_path / "other/SKILL.md").write_text("# Other")
    files = sessions_mod.Registry._starter_files(commands=True, wsgit=False)
    assert files == {"other/SKILL.md": b"# Other"}


def test_custom_skill_root_can_replace_the_app_guide(tmp_path, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_SKILLS", str(tmp_path))
    custom = tmp_path / "building-apps"
    custom.mkdir()
    (custom / "SKILL.md").write_text("# Custom app guide")
    files = sessions_mod.Registry._starter_files(commands=True, wsgit=False)
    assert files == {"building-apps/SKILL.md": b"# Custom app guide"}


def test_the_primer_makes_the_unit_test_runs_part_of_done():
    """The skill is read once; the primer is read every turn, so the
    rule that an app is not done until both runners have run on it (or
    the report says which tier had nothing to test) lives there too."""
    primer = prompts.UNIT_TEST_PRIMER
    assert "Each applicable suite must pass" in primer
    assert "any skipped suite" in primer
    assert "count lines" in primer
    assert "README.md" in primer


def _vendor_inventory():
    import importlib.util

    path = Path(__file__).parent.parent / "scripts" / "vendor_inventory.py"
    spec = importlib.util.spec_from_file_location("vendor_inventory", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_vendor_inventory_matches_the_served_assets():
    """An agent cannot list vendor/, so the skill carries the listing it
    would have made. A listing that drifts from the assets is worse than
    none — it would send the agent at a version or a name that is not
    there, with the skill's own authority behind it — so the committed
    file is what the generator produces from the assets today."""
    inventory = _vendor_inventory()
    committed = inventory.OUT.read_text()
    assert committed == inventory.render(), (
        "references/vendor.md is stale: run scripts/vendor_inventory.py"
    )
    # the listing names what the loader resolves and what the icon
    # bundle exports, so the two other pins agree with it
    for name in ("`@mui/material`", "`house/theme`", "`react-dom/client`"):
        assert name in committed
    assert "## Icons (66 names)" in committed
    assert "--app-primary" in committed
    assert "## Fonts" in committed and "| Fraunces |" in committed


def test_the_skill_says_when_to_read_the_returns_reference():
    """A bare "see returns.md" gets skipped, so the pointer names the
    cases that need it, and the file it names is really there."""
    files = sessions_mod.Registry._starter_files(commands=True, wsgit=False)
    skill = files["building-apps/SKILL.md"].decode()
    assert "more than a few thousand rows" in skill
    for path in ("references/returns.md", "host/references/returns.md"):
        assert f"`{path}`" in skill
        assert "building-apps/" + path in files
    assert "host/references/returns.md" in prompts.FRONTEND_NOTES
    assert "'apache-arrow'" in prompts.FRONTEND_NOTES


def test_the_skill_points_at_the_vendor_inventory():
    assert "host/references/vendor.md" in _app_guide()
    assert "host/references/vendor.md" in prompts.FRONTEND_NOTES


VIDEO_SKILL = Path(__file__).parent.parent / "skills" / "making-videos"
VIDEO_ASSETS = (
    "vendor/hyperframes.runtime.js",
    "vendor/hyperframes-player.js",
    "vendor/anime.min.js",
)


def test_the_video_stack_serves_to_preview_and_publish(studio):
    """The runtime, the player and Anime.js come from the app's own
    origin on both lifecycles, and they are the real builds."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)

    markers = {
        "vendor/hyperframes.runtime.js": b"__hfAnime",
        "vendor/hyperframes-player.js": b"hyperframes-player",
        "vendor/anime.min.js": b"createTimeline",
    }
    for path, marker in markers.items():
        r = client.get(f"/preview/s1/{path}")
        assert r.status_code == 200, path
        assert r.headers["content-type"].startswith("text/javascript"), path
        assert marker in r.content, path
    pub = client.post("/api/sessions/s1/publish").json()
    for path in VIDEO_ASSETS:
        assert client.get(f"{pub['url']}{path}").status_code == 200, path


def test_a_videos_narration_seeks_in_preview_and_publish(studio):
    """A clip a browser cannot fetch part of cannot be seeked, so a
    scrubbed video's narration played from its start, or not at all,
    until playback crossed the clip's start again. Both lifecycles
    answer a byte range."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws
    _seed_app(ws)
    clip = bytes(range(256)) * 8
    ws.files.fs.makedirs("/workspace/app/audio", exist_ok=True)
    ws.files.fs.write("/workspace/app/audio/voice.wav", clip)
    ws.commit()

    pub = client.post("/api/sessions/s1/publish").json()
    for url in ("/preview/s1/audio/voice.wav", f"{pub['url']}audio/voice.wav"):
        r = client.get(url, headers={"Range": "bytes=1000-1099"})
        assert r.status_code == 206, url
        assert r.content == clip[1000:1100], url
        assert r.headers["content-range"] == "bytes 1000-1099/2048", url
        assert r.headers["content-type"] == "audio/wav", url


def test_every_vendor_file_a_skill_names_is_served():
    """A skill that tells an agent to load vendor/x.js when x.js is not
    in appassets sends it at a 404 with the skill's authority behind
    it."""
    skills = Path(__file__).parent.parent / "skills"
    assets = config.app_assets_dir()
    missing = []
    for path in skills.rglob("*"):
        if path.is_file() and path.suffix in (".md", ".html", ".jsx", ".js"):
            for name in set(
                re.findall(r"vendor/([\w.-]+\.(?:js|mjs|css))", path.read_text())
            ):
                if not (assets / name).is_file():
                    missing.append(f"{path.relative_to(skills)}: vendor/{name}")
    assert not missing, missing


def test_the_video_reference_loads_the_runtime_first_and_no_gsap():
    """The two rules the skill leans on hardest. Without the runtime tag
    the player fetches it from a CDN, which offline is a video that
    never moves; and GSAP is not here, so the file an agent copies must
    not reach for it."""
    video = (VIDEO_SKILL / "references" / "video.html").read_text()
    scripts = re.findall(r'<script src="([^"]+)"', video)
    assert scripts[0] == "vendor/hyperframes.runtime.js", scripts
    assert "gsap" not in video.lower()
    assert "window.__hfAnime.push" in video
    assert "autoplay: false" in video
    page = (VIDEO_SKILL / "references" / "index.html").read_text()
    assert '<script src="vendor/hyperframes-player.js">' in page
    assert 'src="video.html"' in page
    # the composition's frame does not share the page's origin (see
    # test_the_skills_check_passes_on_the_reference_video for why)
    assert 'sandbox-origin="opaque"' in page


def test_the_agent_is_pointed_at_the_video_skill():
    notes = prompts.FRONTEND_NOTES
    assert "making-videos" in notes
    assert "vendor/hyperframes-player.js" in notes
    assert "GSAP" in notes
    assert (VIDEO_SKILL / "SKILL.md").is_file()


def _skill_check_steps() -> list:
    """The test_app steps the skill's "Checking it" section prints."""
    skill = (VIDEO_SKILL / "SKILL.md").read_text()
    section = skill.split("## Checking it", 1)[1]
    block = re.search(r"```json\n(.*?)```", section, re.S).group(1)
    return json.loads(block)


def test_the_skills_check_passes_on_the_reference_video(studio):
    """The check the skill tells an agent to run, taken from the skill
    itself and run against the reference it tells the agent to copy. If
    either drifts -- a selector renamed, a scene retimed, a runtime API
    that answers differently -- this fails, rather than an agent's first
    video failing for a reason the skill cannot explain."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    fs = session.ws.files.fs
    fs.makedirs("/workspace/app", exist_ok=True)
    for name in ("index.html", "video.html"):
        fs.write(
            f"/workspace/app/{name}", (VIDEO_SKILL / "references" / name).read_bytes()
        )
    session.ws.commit()

    steps = _skill_check_steps() + [
        # past the skill's steps: both scenes mid-crossfade, then the end
        {
            "eval": "window.__player.seek(3.25); "
            "[+getComputedStyle(document.querySelector('#scene-title .scene-out')).opacity, "
            "+getComputedStyle(document.querySelector('#scene-chart .scene-in')).opacity]"
            ".every(o => o > 0.2 && o < 0.9)"
        },
        {"eval": "window.__player.seek(8.5)"},
        {
            "assert": "getComputedStyle(document.querySelector('#scene-close')).visibility === 'visible'"
        },
        {
            "assert": "getComputedStyle(document.querySelector('#scene-chart')).visibility === 'hidden'"
        },
        {"goto": "index.html"},
        {"assert": "document.querySelector('hyperframes-player').duration === 10"},
    ]
    # the skill says to call it at viewport "hd"
    result = session.runtime.test_app(steps, viewport="hd")
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)  # no chromium

    assert result.ok, result
    duration = next(
        r.value
        for r in result.results
        if r.action.get("eval") == "window.__player.getDuration()"
    )
    assert duration == "10"  # test_app reports values as text
    shots = [s for s in _skill_check_steps() if "screenshot" in s]
    assert len(shots) == 4  # three mid-scene, one on a boundary
    assert {s.get("grid") for s in shots} == {"scenes"}
    # ...which come back as ONE image, as wide as the 1920px stage
    (grid,) = result.captures
    assert int.from_bytes(grid.png[16:20], "big") == 1920
    crossfade = next(
        r for r in result.results if "seek(3.25);" in r.action.get("eval", "")
    )
    assert crossfade.value == "True", crossfade  # both scenes partly visible
    assert not result.rejected  # nothing reached for a CDN
    # The player page loads too (the default page and the goto above).
    # With a same-origin sandbox on the composition's frame, every such
    # run logged "An iframe which has both allow-scripts and
    # allow-same-origin ... can escape its sandboxing": noise in every
    # video check, and a warning an agent would go and "fix".
    assert not [line for line in result.console if "sandbox" in line.lower()]


def _narration_check_steps() -> list:
    """The narration steps the skill's "Checking it" section prints."""
    skill = (VIDEO_SKILL / "SKILL.md").read_text()
    section = skill.split("**Narration** needs checking too", 1)[1]
    block = re.search(r"```json\n(.*?)```", section, re.S).group(1)
    return json.loads(block)


def _silent_wav(seconds: float) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\0\0" * int(24000 * seconds))
    return buf.getvalue()


def test_the_narrated_scene_plays_where_the_skill_says(studio):
    """The narrated-scene reference, placed twice in the reference video
    as the long-video recipe places scenes, and checked with the
    narration steps the skill prints: both clips load, the voice sits
    0.4s into its scene wherever the scene is placed, and each scene's
    styles stay its own although both land in one page. The steps wait
    for the voice rather than for a length of time: the player's clock
    follows the clip that is playing, so it holds still when the browser
    is slow to start its sound."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    fs = session.ws.files.fs
    refs = VIDEO_SKILL / "references"
    fs.makedirs("/workspace/app/audio", exist_ok=True)
    fs.write("/workspace/app/index.html", (refs / "index.html").read_bytes())
    scene = (refs / "narrated-scene.html").read_text()
    fs.write("/workspace/app/intro.html", scene.encode())
    # a second scene from the same template, told apart by its styles
    outro = scene.replace("intro", "outro").replace(
        "font-size: 120px", "font-size: 60px"
    )
    fs.write("/workspace/app/outro.html", outro.encode())
    for name in ("intro", "outro"):
        fs.write(f"/workspace/app/audio/{name}.wav", _silent_wav(3.4))
    video = (
        (refs / "video.html")
        .read_text()
        .replace('data-duration="10"', 'data-duration="19.1"', 1)
    )
    end = video.rindex("</div>")
    video = (
        video[:end]
        + '  <div data-composition-id="intro" data-composition-src="intro.html"'
        ' data-start="10" data-duration="4.8"></div>\n'
        '  <div data-composition-id="outro" data-composition-src="outro.html"'
        ' data-start="14.3" data-duration="4.8"></div>\n' + video[end:]
    )
    fs.write("/workspace/app/video.html", video.encode())
    session.ws.commit()

    steps = (
        [{"goto": "video.html"}, {"assert": "window.__playerReady === true"}]
        + _narration_check_steps()
        + [
            {"eval": "window.__player.seek(11.5); true"},
            {
                "eval": "[getComputedStyle(document.querySelector('.intro-title')).fontSize, "
                "getComputedStyle(document.querySelector('.outro-title')).fontSize]"
            },
        ]
    )
    result = session.runtime.test_app(steps, viewport="hd")
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)  # no chromium
    assert result.ok, result
    values = [r.value for r in result.results if "eval" in r.action]
    loaded, _, timing, _, _, sizes = values
    assert "True" in loaded and "False" not in loaded  # both clips loaded
    video_time, voice_time = (float(n) for n in re.findall(r"\d+\.?\d*", timing))
    assert voice_time > 0.5  # it played, and the clock with it
    # 0.4s into a scene placed at 10s: the voice counts from the scene
    assert voice_time == pytest.approx(video_time - 10 - 0.4, abs=0.15)
    assert "120px" in sizes and "60px" in sizes  # scoped, not shared


# Taps everything the page sends to its speakers, so a test can read
# how loud the video plays: the runtime routes clips through Web Audio,
# where a clip's volume never shows on the element itself.
_AUDIO_TAP = """<script>
(() => {
  const connect = AudioNode.prototype.connect;
  AudioNode.prototype.connect = function (dest, ...rest) {
    if (dest instanceof AudioDestinationNode) {
      window.__tap ??= Object.assign(dest.context.createAnalyser(), {fftSize: 2048});
      connect.call(this, window.__tap);
    }
    return connect.call(this, dest, ...rest);
  };
})();
</script>"""

# Plays the bed and reads how loud it is inside its one-second fade-in
# and past it. Each reading is filed under the clip's own time, taken in
# the page: a browser slow to start its sound, or a driver slow to send
# the next step, moves neither.
_LOUDNESS = """(async () => {
  const bed = document.querySelector('audio.clip'), heard = [];
  window.__player.play();
  while (bed.currentTime < 1.8) {
    await new Promise(r => setTimeout(r, 30));
    const b = new Float32Array(2048);
    window.__tap.getFloatTimeDomainData(b);
    heard.push([bed.currentTime, Math.sqrt(b.reduce((s, x) => s + x * x, 0) / b.length)]);
  }
  window.__player.pause();
  const mean = (from, to) => {
    const at = heard.filter(([t]) => t > from && t < to).map(([, loud]) => loud);
    return at.reduce((s, x) => s + x, 0) / at.length;
  };
  return [mean(0.1, 0.6), mean(1.2, 1.8)];
})()"""


def _steady_tone_wav(seconds: float) -> bytes:
    """A steady 440Hz tone, so loudness reads the same at every moment."""
    rate = 24000
    frames = b"".join(
        struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / rate)))
        for i in range(int(rate * seconds))
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return buf.getvalue()


def test_the_music_bed_plays_as_quietly_as_the_skill_says(studio):
    """The skill's music-bed clip, copied from SKILL.md into the
    reference video: it plays, at its data-volume against the same clip
    at full volume, and fades in. A runtime that dropped the attribute
    would put the music over the narration at full volume."""
    pytest.importorskip("playwright")
    skill = (VIDEO_SKILL / "SKILL.md").read_text()
    bed = re.search(r'<audio class="clip" src="audio/bed\.mp3".*?>', skill, re.S)
    bed = re.sub(r"\s+", " ", bed.group(0)).replace("bed.mp3", "bed.wav")
    volume = float(re.search(r'data-volume="([\d.]+)"', bed).group(1))
    assert 'data-fade-in="' in bed and "crossorigin" in bed

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    fs = session.ws.files.fs
    fs.makedirs("/workspace/app/audio", exist_ok=True)
    fs.write("/workspace/app/audio/bed.wav", _steady_tone_wav(10))
    video = (VIDEO_SKILL / "references" / "video.html").read_text()
    video = video.replace("<head>", "<head>" + _AUDIO_TAP, 1)
    end = video.rindex("</div>")
    for name, clip in (
        ("quiet", bed),
        ("full", re.sub(r' data-volume="[\d.]+"', "", bed)),
    ):
        page = video[:end] + "  " + clip + "\n" + video[end:]
        fs.write(f"/workspace/app/{name}.html", page.encode())
    session.ws.commit()

    def loudness(name):
        result = session.runtime.test_app(
            [
                {"goto": f"{name}.html"},
                {"assert": "window.__playerReady === true"},
                {"eval": _LOUDNESS},
            ]
        )
        if result.load_error and "unavailable" in result.load_error:
            pytest.skip(result.load_error)  # no chromium
        assert result.ok, result
        return json.loads(result.results[-1].value)

    quiet_in, quiet = loudness("quiet")
    full_in, full = loudness("full")
    assert full > 0.05  # the tone plays
    assert quiet / full == pytest.approx(volume, abs=0.05)
    assert quiet_in < quiet * 0.8 and full_in < full * 0.8  # fading in


def test_the_server_module_defines_everything_before_its_main_guard():
    """`python -m nontainer_studio.server` runs main() at the guard, so
    anything defined below it does not exist yet when build_app needs
    it. The guard stays the module's last statement."""
    source = Path(server.__file__).read_text()
    body = ast.parse(source).body
    guard = body[-1]
    assert isinstance(guard, ast.If) and "__main__" in ast.unparse(guard.test)


def _published_token(client, registry) -> str:
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    return client.post("/api/sessions/s1/publish").json()["token"]


def test_a_snapshot_dropped_while_held_closes_when_the_last_request_lets_go(
    studio,
):
    """Out of routing, then closed: a snapshot a request still holds
    when its app is unpublished (or repointed) is retired, not closed,
    so a request that looked it up just before the drop still has a
    snapshot that runs handlers. On a dud rung a closed one refuses
    them. The last request out closes it."""
    client, registry = studio
    token = _published_token(client, registry)
    held = registry.acquire_snapshot(token)
    assert held is not None

    assert client.delete(f"/api/apps/{token}").status_code == 200
    assert registry.resolve(token) is None  # out of routing
    assert not held._closed  # but not closed under the request
    registry.release_snapshot(held)
    assert held._closed
    assert registry._holds == {} and registry._retired == {}


def test_a_held_dud_snapshot_still_runs_handlers_after_its_app_is_dropped(
    studio, monkeypatch
):
    """Why holding matters: on the dud rung a closed snapshot refuses
    handlers (`DudExecutor is closed`), so a request that looked the
    snapshot up just before an unpublish would have failed."""
    pytest.importorskip("dud", reason="the [dud] extra is optional")
    from nontainer.apps import AppRuntime
    from nontainer.apps import request as make_request

    monkeypatch.setenv("NONTAINER_STUDIO_EXECUTOR", "dud")
    client, registry = studio
    token = _published_token(client, registry)
    held = registry.acquire_snapshot(token)
    assert client.delete(f"/api/apps/{token}").status_code == 200

    wire = AppRuntime(
        held, registry.apps, frozen=True, log_sink=lambda m: None
    ).dispatch(make_request("GET", "/api/count"))
    assert wire.status == 200, wire.content
    registry.release_snapshot(held)
    assert held._closed


def test_a_snapshot_nothing_holds_closes_when_dropped(studio):
    client, registry = studio
    token = _published_token(client, registry)
    snapshot = registry.resolve(token)
    assert client.delete(f"/api/apps/{token}").status_code == 200
    assert snapshot._closed


def test_a_served_request_lets_go_of_its_snapshot(studio):
    """The /apps mount acquires the snapshot for each request and
    releases it once the response is sent, so a request never holds
    one past its end."""
    client, registry = studio
    token = _published_token(client, registry)
    r = client.get(f"/apps/{token}/api/count")
    assert r.status_code == 200, r.text
    assert registry._holds == {}
    # and a snapshot served that way still closes at once when dropped
    snapshot = registry.resolve(token)
    assert client.delete(f"/api/apps/{token}").status_code == 200
    assert snapshot._closed


def _tone_wav() -> bytes:
    import io
    import math
    import struct
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(
            b"".join(
                struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / 8000)))
                for i in range(8000)
            )
        )
    return buf.getvalue()


@pytest.mark.parametrize("crossorigin", [True, False])
def test_a_sound_clip_needs_crossorigin_under_the_opaque_player(studio, crossorigin):
    """The reference player frames the composition on an opaque origin,
    so the runtime can route a sound clip through Web Audio only when
    the clip opts into CORS; without `crossorigin` it falls back to plain
    playback (no fades, effects, groups) and says so in the console. The
    skill tells agents to add it; this pins why."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    fs = session.ws.files.fs
    fs.makedirs("/workspace/app", exist_ok=True)
    fs.write(
        "/workspace/app/index.html",
        (VIDEO_SKILL / "references" / "index.html").read_bytes(),
    )
    fs.write("/workspace/app/tone.wav", _tone_wav())
    attr = " crossorigin" if crossorigin else ""
    fs.write(
        "/workspace/app/video.html",
        f"""<!doctype html><html><head>
<script src="vendor/hyperframes.runtime.js"></script></head><body>
<div id="root" data-composition-id="main" data-start="0" data-duration="3"
     data-width="1920" data-height="1080">
  <audio class="clip" data-start="0" data-duration="1" src="tone.wav"{attr}></audio>
</div></body></html>""".encode(),
    )
    session.ws.commit()
    result = session.runtime.test_app(
        [
            {"wait": 2000},
            {"eval": "document.querySelector('hyperframes-player').play()"},
            {"wait": 1000},
        ]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)  # no chromium
    bypassed = any("runtime_web_audio_bypass" in line for line in result.console)
    assert bypassed is not crossorigin, result.console


BROKEN_SCRUB = b"""<!doctype html><html><head>
<script src="vendor/hyperframes.runtime.js"></script><script src="vendor/anime.min.js"></script>
</head><body>
<div id="root" data-composition-id="main" data-start="0" data-duration="10"
     data-width="1920" data-height="1080">
  <div class="clip" id="scene-title" data-start="0" data-duration="10">
    <div id="q4" style="height: 600px"></div><div id="tag">tag</div>
  </div>
</div>
<script>
  // Two steps on one property of one element: right forwards, wrong
  // after a backwards seek -- the mistake the skill's check exists for.
  const tl = anime.createTimeline({ autoplay: false });
  tl.add('#tag', { opacity: [0, 1], duration: 500 }, 1000)
    .add('#tag', { opacity: [1, 0], duration: 500 }, 8000);
  window.__hfAnime = [tl];
</script></body></html>"""


def test_the_skills_scrub_check_catches_two_steps_on_one_property(studio):
    """The backwards-scrub steps are there to catch one mistake, seen in
    a real model's video: two Anime.js steps on the same property. The
    same steps pass on the reference (above) and fail on this."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    fs = session.ws.files.fs
    fs.makedirs("/workspace/app", exist_ok=True)
    fs.write("/workspace/app/video.html", BROKEN_SCRUB)
    session.ws.commit()

    steps = _skill_check_steps()
    scrub = steps[
        steps.index(next(s for s in steps if "__snap =" in s.get("eval", ""))) :
    ]
    result = session.runtime.test_app(
        [{"goto": "video.html"}, {"assert": "window.__playerReady === true"}] + scrub,
        assert_timeout_ms=1500,
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)  # no chromium
    assert not result.ok
    assert not result.results[-1].ok  # the comparison is what failed


ADAPTED = VIDEO_SKILL / "references" / "hyperframes"


def test_the_adapted_hyperframes_guides_carry_their_license_and_fit_here():
    """Apache-2.0 asks for the license and a note of what changed; this
    workspace asks that a guide not send an agent at a CLI, a CDN or a
    library that is not here."""
    assert "Apache License" in (ADAPTED / "LICENSE").read_text()
    guides = sorted(ADAPTED.glob("*.md"))
    assert [g.name for g in guides] == ["animejs.md", "css-animations.md"]
    skill = (VIDEO_SKILL / "SKILL.md").read_text()
    for guide in guides:
        text = guide.read_text()
        head = text.split("\n\n", 1)[0]
        assert "Adapted from HyperFrames v0.8.92" in head, guide.name
        assert "Copyright 2026 HeyGen, Inc." in head, guide.name
        assert "Changed for this workspace" in head, guide.name
        assert "npx" not in text and "hyperframes lint" not in text, guide.name
        assert "gsap" not in text.lower(), guide.name
        assert f"references/hyperframes/{guide.name}" in skill, guide.name
    anime = (ADAPTED / "animejs.md").read_text()
    assert '<script src="vendor/anime.min.js"></script>' in anime


APP_ASSETS = Path(__file__).parent.parent / "nontainer_studio" / "appassets"
FONT_FAMILIES = (
    "Inter",
    "Public Sans",
    "Space Grotesk",
    "Fraunces",
    "Source Serif 4",
    "JetBrains Mono",
    "Archivo",
)


def test_fonts_css_and_the_font_files_agree():
    """Every file fonts.css names is there, every font file there is
    named, each family carries its license, and the fetch script is
    what produced them -- so none of the three can drift alone."""
    css = (APP_ASSETS / "fonts.css").read_text()
    named = set(re.findall(r'url\("fonts/([^"]+)"\)', css))
    present = {p.name for p in (APP_ASSETS / "fonts").glob("*.woff2")}
    assert named == present
    assert set(re.findall(r'font-family:\s*"([^"]+)"', css)) == set(FONT_FAMILIES)
    fetch = (
        Path(__file__).parent.parent / "scripts" / "fetch-appassets.sh"
    ).read_text()
    for name in present:
        assert f" {name}" in fetch, name
    for family in {n.removesuffix(".woff2").removesuffix("-italic") for n in present}:
        license = APP_ASSETS / "fonts" / f"LICENSE-{family}.txt"
        assert "SIL OPEN FONT LICENSE" in license.read_text(), family


def test_the_fonts_serve_to_preview_and_publish(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    _seed_app(registry.get("s1").ws)
    pub = client.post("/api/sessions/s1/publish").json()
    for base in ("/preview/s1/", pub["url"]):
        r = client.get(f"{base}vendor/fonts.css")
        assert r.status_code == 200, base
        assert r.headers["content-type"].startswith("text/css"), base
        r = client.get(f"{base}vendor/fonts/inter.woff2")
        assert r.status_code == 200, base
        assert r.headers["content-type"] == "font/woff2", base
        assert r.content[:4] == b"wOF2", base


FONTS_PAGE = b"""<!doctype html><html><head>
<link rel="stylesheet" href="vendor/fonts.css"></head><body><p id="t">Aa</p>
<script>
  window.loaded = Promise.all(%s.map(async (family) => {
    const faces = await document.fonts.load('600 40px "' + family + '"', 'Aa');
    return [family, faces.length];
  }));
</script></body></html>"""


def test_every_vendored_font_loads_in_a_browser(studio):
    """Declared is not loaded: each family resolves to a face the
    browser fetched from vendor/, with nothing asked of the network."""
    pytest.importorskip("playwright")
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    session.ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    session.ws.files.fs.write(
        "/workspace/app/index.html", FONTS_PAGE % json.dumps(FONT_FAMILIES).encode()
    )
    session.ws.commit()
    result = session.runtime.test_app(
        [{"eval": "window.loaded.then((r) => JSON.stringify(r))"}]
    )
    if result.load_error and "unavailable" in result.load_error:
        pytest.skip(result.load_error)  # no chromium
    assert result.ok, result
    # test_app reports a string value as its repr
    loaded = dict(json.loads(ast.literal_eval(result.results[0].value)))
    assert loaded == {family: 1 for family in FONT_FAMILIES}
    assert not result.rejected


def test_the_shell_serves_its_fonts_itself():
    """The studio's own page loaded Fraunces and Public Sans from Google
    Fonts, its one request off its own origin. It now takes the vendored
    files, which the build copies into static/ unchanged."""
    root = Path(__file__).parent.parent
    app_css = (root / "frontend" / "src" / "app.css").read_text()
    assert "googleapis" not in app_css and "gstatic" not in app_css
    static = root / "nontainer_studio" / "static"
    for path in static.rglob("*"):
        if path.suffix in (".css", ".js", ".html"):
            text = path.read_text()
            assert "fonts.googleapis" not in text, path
            assert "fonts.gstatic" not in text, path
    built = {p.name.rsplit("-", 1)[0]: p for p in (static / "assets").glob("*.woff2")}
    assert set(built) == {"fraunces", "public-sans", "public-sans-italic"}
    for stem, path in built.items():
        assert (
            path.read_bytes() == (APP_ASSETS / "fonts" / f"{stem}.woff2").read_bytes()
        )


def test_an_older_session_sees_the_current_starter_skills(studio):
    """A session from before the skills were mounted holds copies of its
    own in the tree. The mount shadows them, so it reads the text this
    server ships: no reference it is told to read is missing, and an
    old copy never wins."""
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    store_path = registry._store.path
    registry.close()

    from nontainer import Store

    old = Store(store_path)
    ws = old.open("s1")  # as an older studio wrote it: no mounts
    ws.files.write("/workspace/skills/building-apps/SKILL.md", "an old copy")
    ws.commit()
    ws.close()
    old.close()

    reborn = sessions_mod.Registry(model_factory=lambda *a: None, store=store_path)
    _fake(reborn)
    try:
        fs = reborn.open("s1").ws.files.fs
        text = fs.read("/workspace/skills/building-apps/SKILL.md").decode()
        assert text != "an old copy" and "ws-curl" in text
        assert fs.exists("/workspace/skills/building-apps/host/references/vendor.md")
    finally:
        reborn.close()


def test_the_ecosystem_skill_carries_the_installed_readmes(studio, monkeypatch):
    """The ecosystem skill's references are the READMEs of the packages
    installed here, read from their metadata, so they describe the
    versions this server runs. A package that is not installed has no
    file, and like the rest of the skill they are read-only."""
    from importlib.metadata import version

    monkeypatch.setattr(
        studio_skills, "_ECOSYSTEM_PACKAGES", ("kvgit", "termish", "not-a-package-here")
    )
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    fs = session.ws.files.fs
    refs = "/workspace/skills/nontainer-ecosystem/references"
    assert fs.exists("/workspace/skills/nontainer-ecosystem/SKILL.md")
    assert sorted(fs.list(refs)) == ["kvgit.md", "termish.md"]
    kvgit = fs.read(f"{refs}/kvgit.md").decode()
    assert kvgit.startswith(f"<!-- kvgit {version('kvgit')}: ")
    assert "# kvgit" in kvgit
    assert not session.ws.uncommitted
    with pytest.raises(PermissionError):
        fs.remove(f"{refs}/kvgit.md")


def test_generated_skill_files_follow_the_server(studio, monkeypatch):
    """A generated reference describes the server, not the session: an
    upgraded package's README replaces the old one and an uninstalled
    package's goes, in the next session opened. The starter set is
    named by a hash of what it holds, so the new one is a set of its
    own rather than an edit to one a session may still have mounted."""

    installed = {"alpha": "1.0", "beta": "1.0"}

    def readmes():
        return {
            f"references/{name}.md": (f"{name} {v}", f"\n# {name} {v}\n".encode())
            for name, v in installed.items()
        }

    monkeypatch.setitem(
        studio_skills._GENERATED_SKILL_FILES, "nontainer-ecosystem", readmes
    )
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    refs = "/workspace/skills/nontainer-ecosystem/references"
    first = registry.get("s1").ws.files.fs
    assert "# alpha 1.0" in first.read(f"{refs}/alpha.md").decode()
    sets_before = set((registry._store.path / ".skills").iterdir())
    registry.close()
    registry._sessions.clear()

    installed.update(alpha="2.0")  # upgraded
    del installed["beta"]  # uninstalled
    reopened = registry.open("s1")
    fs = reopened.ws.files.fs
    assert "# alpha 2.0" in fs.read(f"{refs}/alpha.md").decode()
    assert not fs.exists(f"{refs}/beta.md")
    assert not reopened.ws.uncommitted
    # the old set is still on disk, untouched, beside the new one
    assert sets_before < set((registry._store.path / ".skills").iterdir())


# -- the inbox: messages queued while the agent works -------------------------


SLOW_THEN_MORE = (
    '!tool run_python {"code": "import time; time.sleep(2)"}\n'
    '!tool file_write {"path": "/workspace/after.md", "content": "done"}\n'
    "!text All set."
)


def _await(predicate, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition never held")


def _stored_messages(registry, name: str) -> list:
    """Every message of every stored run, as the agent's memory holds
    them — the model's view, which is not the transcript's."""
    return [m for run in _stored_runs(registry, name) for m in run.messages]


def test_a_note_queued_mid_turn_rides_out_with_the_next_tool_result(
    scripted, monkeypatch
):
    """The whole point, on the real stack: a message queued while a
    tool is running reaches the MODEL with that tool's result, and
    reaches the TRANSCRIPT as its own event — never inside the tool
    box, which shows what the tool said. (With detaching off: a call
    the person speaks over comes back early otherwise, test_detach.)"""
    monkeypatch.setenv("NONTAINER_STUDIO_DETACH", "off")
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    started = client.post("/api/sessions/s1/chat", json={"message": SLOW_THEN_MORE})
    assert started.status_code == 200
    # sent through the route, mid-tool: the tool runs on a worker
    # thread, so the server is still answering while it does
    _await(lambda: session.busy)
    time.sleep(0.5)
    queued = client.post(
        "/api/sessions/s1/chat", json={"message": "switch the chart to a log scale"}
    )
    assert queued.status_code == 202
    note_id = queued.json()["queued"]

    events = _collect_until_done(client, "s1", since=started.json()["since"])
    kinds = [e["type"] for e in events]
    interject = next(e for e in events if e["type"] == "interject")
    assert interject["text"] == "switch the chart to a log scale"
    assert interject["id"] == note_id
    # in the slot it arrived in: after the tool it was delivered with
    # started, and with no `head` — the turn began before it was said,
    # so there is no pre-turn commit an edit could rewind to
    assert kinds.index("interject") > kinds.index("tool_start")
    # and before the result it rode out on
    assert "tool_end" in kinds[kinds.index("interject") :]
    assert "head" not in interject

    # the tool box shows the tool's own output, not the note
    for event in events:
        if event["type"] == "tool_end":
            assert "---- inbox ----" not in event["result"]

    # the model, though, read it, once, with that round's results
    carried = [
        n for n in loops.notes_read(session) if "switch the chart to a log scale" in n
    ]
    assert len(carried) == 1

    # delivered once, and nothing is left waiting
    assert session.inbox.pending() == []
    assert session.inbox.delivered() == []
    assert kinds.count("interject") == 1
    assert kinds.count("user") == 1  # no follow-up turn: it was delivered


def test_a_note_queued_after_the_last_tool_call_starts_a_follow_up_turn(
    scripted, monkeypatch
):
    """A run can end without calling another tool, and then there is no
    result left to deliver with. The queue is not dropped: the turn
    chain starts another turn with it, as an ordinary message of the
    human's — editable, because that turn began with it."""

    async def slow_reply(plan):
        # widen the window between the last tool result and the end of
        # the run, where a real model spends its time writing prose
        if not plan.calls:
            await asyncio.sleep(0.8)

    loops.patch_reply(monkeypatch, slow_reply)

    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    started = client.post(
        "/api/sessions/s1/chat",
        json={"message": _script("/workspace/note.md", "one", "Wrote it.")},
    )
    since = started.json()["since"]
    # wait for the tool to finish: from here the run has no further
    # tool result to carry anything
    _await(
        lambda: any(
            e["type"] == "tool_end"
            for e in client.get(f"/api/sessions/s1/events?since={since}&wait=0").json()[
                "events"
            ]
        )
    )
    queued = client.post("/api/sessions/s1/chat", json={"message": "and a chart too"})
    assert queued.status_code == 202

    _await(
        lambda: (
            len(
                [
                    e
                    for e in client.get(
                        f"/api/sessions/s1/events?since={since}&wait=0"
                    ).json()["events"]
                    if e["type"] == "done"
                ]
            )
            == 2
        )
    )
    events = client.get(f"/api/sessions/s1/events?since={since}&wait=0").json()[
        "events"
    ]
    users = [e for e in events if e["type"] == "user"]
    assert [u["text"] for u in users] == [
        _script("/workspace/note.md", "one", "Wrote it."),
        "and a chart too",
    ]
    # an ordinary user event: it began its turn, so it carries the head
    # an edit rewinds to — and it names the queued message it came
    # from, which is how the shell stops showing it as waiting
    assert users[1]["head"]
    assert users[1]["from_queue"] == [queued.json()["queued"]]
    assert "from_queue" not in users[0]
    assert not any(e["type"] == "interject" for e in events)
    assert session.inbox.pending() == []
    assert session.inbox.delivered() == []


class StoppedAgent:
    """A turn that reads a queued note at its tool call and is then
    stopped — the two halves of the cancel rule in one stream. The
    drain is what the delivery hook does at a tool result; the put
    stands for a human queueing another message while the turn is
    being stopped."""

    def __init__(self, inbox) -> None:
        self.inbox = inbox
        self.delivered: list = []

    async def arun(self, message: str, stream: bool = True, stream_events: bool = True):
        tool = SimpleNamespace(tool_name="terminal", tool_args={"command": "ls"})
        yield SimpleNamespace(event="ToolCallStarted", tool=tool, run_id="run-1")
        self.delivered = self.inbox.drain()
        yield SimpleNamespace(
            event="ToolCallCompleted",
            tool=SimpleNamespace(tool_name="terminal", result="a.txt"),
        )
        self.inbox.put("and one more thing")
        yield SimpleNamespace(event="RunCancelled", run_id="run-1")


@pytest.mark.agno_only("fakes or reads agno's own agent")
def test_a_stop_settles_what_was_delivered_and_keeps_what_was_not(tmp_path):
    """agno runs no post hook for a cancelled run, and the studio keeps
    that run's messages — so the model DID read the notes it was
    handed, and the turn's cancel path has to settle them or the next
    turn says them all again. What never left the queue stays there,
    waiting for the human's own next send: a turn they stopped stays
    stopped."""
    registry = sessions_mod.Registry(model_factory=lambda *a: None, store=tmp_path)
    registry._build_agent = lambda *a, **k: StoppedAgent(k["inbox"])
    with TestClient(server.build_app(registry)) as client:
        client.post("/api/sessions", json={"name": "s1"})
        session = registry.get("s1")
        read = session.inbox.put("use a log scale")

        started = client.post("/api/sessions/s1/chat", json={"message": "go"})
        events = _collect_until_done(client, "s1", since=started.json()["since"])

        assert [n.id for n in session.driver.agent.delivered] == [read.id]
        # settled: nothing will hand it to the model a second time
        assert session.inbox.delivered() == []
        # and the one that never reached it is still waiting, with no
        # turn started to carry it
        assert [n.text for n in session.inbox.pending()] == ["and one more thing"]
        assert [e["type"] for e in events].count("user") == 1
        assert [e["type"] for e in events].count("done") == 1
    registry.close()


# -- provider errors: the turn resumes where it stopped ------------------------


RESUMING = "provider error — resuming the turn where it stopped"

WRITE_FAIL_ANSWER = (
    '!tool file_write {"path": "/workspace/a.txt", "content": "A"}\n'
    "!fail provider overloaded\n"
    "!text wrote a"
)

SLOW_FAIL_ANSWER = (
    '!tool run_python {"code": "import time; time.sleep(2)"}\n'
    "!fail provider overloaded\n"
    "!text all set"
)


def _stored_runs(registry, name: str) -> list:
    """The session's stored runs, the same shape on either loop."""
    return loops.stored_runs(registry.open(name))


def _notices(events: list[dict]) -> list[str]:
    return [e["text"] for e in events if e["type"] == "notice"]


def _prose(events: list[dict]) -> str:
    return "".join(e["delta"] for e in events if e["type"] == "text")


@pytest.mark.agno_only("agno's dummy model itself; test_agex_loop has agex's")
def test_the_dummy_spends_one_fail_per_call_and_only_on_the_reply():
    """The scripted failure the tests below lean on: the call that would
    emit the tool calls proceeds, each ``!fail`` costs the reply call
    one attempt, and a model offered no tools never fails."""
    from agno.exceptions import ModelProviderError
    from agno.models.message import Message

    from nontainer_studio.dummy import DummyModel

    model = DummyModel()
    script = Message(
        role="user",
        content='!tool file_write {"path": "/a", "content": "A"}\n'
        "!fail one\n!fail two\n!text done",
    )
    offered = {"tools": [{"type": "function"}]}
    assert model.invoke([script], **offered).tool_calls
    after_tools = [script, Message(role="tool", content="wrote /a")]
    for expected in ("one", "two"):
        with pytest.raises(ModelProviderError, match=expected):
            model.invoke(after_tools, **offered)
    assert model.invoke(after_tools, **offered).content == "done"
    # the naming pass: a tool-less agent reading the transcript
    fresh = Message(role="user", content="!fail one\n!text done")
    assert DummyModel().invoke([fresh]).content == "done"


def test_a_provider_error_resumes_the_run_where_it_stopped(scripted, caplog):
    """A failure after the tools ran does not restart the turn: the SAME
    run resumes, holding the tool call it already made, and answers. The
    file is written once and stays; memory holds one run with both
    halves; the human reads one notice and no error.

    Agno may replay its pre-hooks on a continuation. Studio should
    only begin inbox delivery on the fresh run, so nontainer never
    sees a second start for this run id."""

    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    events = _run(client, "s1", WRITE_FAIL_ANSWER)
    kinds = [e["type"] for e in events]

    assert _notices(events) == [RESUMING]
    assert "error" not in kinds
    assert kinds.count("tool_start") == 1  # the write was not redone
    assert _prose(events) == "wrote a"
    assert session.ws.files.fs.read("/workspace/a.txt") == b"A"

    runs = _stored_runs(registry, "s1")
    assert [r.run_id for r in runs] == [events[-1]["run_id"]]
    run = runs[0]
    assert run.status == "completed"
    roles = [m.role for m in run.messages]
    assert roles.count("user") == 1 and roles.count("tool") == 1
    assert "wrote /workspace/a.txt" in str(
        next(m for m in run.messages if m.role == "tool").content
    )
    assert run.messages[-1].role == "assistant"
    assert run.messages[-1].content == "wrote a"
    assert not any("turn aborted early" in str(m.content) for m in run.messages)
    assert "agno restarted run" not in caplog.text


def test_resumes_that_all_fail_end_the_turn_and_keep_the_run(scripted):
    """A bounded number of resumes. When every one fails the turn ends
    in an error that says it was the provider, how often, and how to go
    on; the file stays, and the run is kept: the next turn's model reads
    the tool call it made and the note that the turn was cut short."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    script = WRITE_FAIL_ANSWER.replace(
        "!fail provider overloaded",
        "!fail provider overloaded\n!fail down\n!fail down\n!fail still down",
    )
    events = _run(client, "s1", script)

    assert _notices(events) == [
        RESUMING,
        "provider error again — resuming in 0s (try 2 of 3)",
        "provider error again — resuming in 0s (try 3 of 3)",
    ]
    (error,) = [e["message"] for e in events if e["type"] == "error"]
    # the provider's own words, however the loop spells its error
    assert error.startswith("the model provider failed 4 times in a row (last: ")
    assert "still down" in error
    assert error.endswith(
        "). Everything up to here is kept; send a message to continue."
    )
    assert _prose(events) == ""
    assert session.ws.files.fs.read("/workspace/a.txt") == b"A"
    (run,) = _stored_runs(registry, "s1")
    assert any(
        m.role == "tool" and "wrote /workspace/a.txt" in m.content for m in run.messages
    )
    assert "the model provider failed 4 times in a row" in run.messages[-1].content


def test_a_resume_that_fails_is_followed_by_another(scripted):
    """A provider that stalls again on the first resume, five seconds
    after it stalled, is often fine a little later; the turn tries again
    instead of handing the human a "go on" to type."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    script = WRITE_FAIL_ANSWER.replace(
        "!fail provider overloaded", "!fail provider overloaded\n!fail still down"
    )
    events = _run(client, "s1", script)

    assert _notices(events) == [
        RESUMING,
        "provider error again — resuming in 0s (try 2 of 3)",
    ]
    assert [e for e in events if e["type"] == "error"] == []
    assert _prose(events) == "wrote a"
    assert session.ws.files.fs.read("/workspace/a.txt") == b"A"


def test_an_edit_rerunning_a_failing_turn_fails_afresh(scripted):
    """The scripted failure is spent per message, not per text: an edit
    that reruns the turn word for word sends a new message, and the
    provider fails on it again, as it would on any new message."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    assert _notices(_run(client, "s1", WRITE_FAIL_ANSWER)) == [RESUMING]
    (seq,) = [e["seq"] for e in session.events if e["type"] == "user"]
    r = client.post(
        "/api/sessions/s1/edit", json={"seq": seq, "message": WRITE_FAIL_ANSWER}
    )
    assert r.status_code == 200, r.text
    events = _collect_until_done(client, "s1", since=r.json()["since"])

    assert _notices(events) == [RESUMING]
    assert _prose(events) == "wrote a"


@pytest.mark.agno_only("agno's check of what is worth retrying; agex has its own")
def test_a_request_the_provider_refuses_is_not_resumed(tmp_path):
    """A 400 is the provider refusing the request, and a resume would
    send the same request again: the turn ends in an error at once, the
    run kept with what it did."""
    from agno.exceptions import ModelProviderError

    from nontainer_studio import providers
    from nontainer_studio.dummy import DummyModel

    class Refusing(DummyModel):
        def _maybe_fail(self, messages, offered):
            try:
                super()._maybe_fail(messages, offered)
            except ModelProviderError as e:
                raise ModelProviderError(str(e), status_code=400) from None

    registry = sessions_mod.Registry(
        model_factory=lambda spec=None: providers._with_retries(Refusing()),
        store=tmp_path,
    )
    with TestClient(server.build_app(registry)) as client:
        client.post("/api/sessions", json={"name": "s1"})
        session = registry.get("s1")
        events = _run(client, "s1", WRITE_FAIL_ANSWER)
        files = session.ws.files.fs
        assert files.read("/workspace/a.txt") == b"A"
        (run,) = _stored_runs(registry, "s1")
    registry.close()

    assert _notices(events) == []
    (error,) = [e["message"] for e in events if e["type"] == "error"]
    assert error.startswith("the model provider refused the request (400): ")
    assert "provider overloaded" in error
    assert "the model provider refused the request" in run.messages[-1].content


def test_a_stopped_turn_is_kept_and_not_resumed(scripted):
    """A stop stays a stop: the run is cancelled at the tool it was
    running, nothing resumes it, and it is kept as stopped by the
    user."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    started = client.post("/api/sessions/s1/chat", json={"message": SLOW_FAIL_ANSWER})
    _await(lambda: session.run_id is not None)
    assert client.post("/api/sessions/s1/cancel", json={}).status_code == 200
    events = _collect_until_done(client, "s1", since=started.json()["since"])

    assert _notices(events) == ["turn stopped"]
    assert _prose(events) == ""
    runs = _stored_runs(registry, "s1")
    assert len(runs) == 1
    assert "stopped by the user" in runs[0].messages[-1].content


FOREVER = '!tool run_python {"code": "while True:\\n    pass"}\n!text never said'


def _no_tick_limit(monkeypatch):
    """Code that only a stop ends: no tick limit to end it first."""
    from dataclasses import replace

    config = sessions_mod.Registry._python_config
    monkeypatch.setattr(
        sessions_mod.Registry,
        "_python_config",
        staticmethod(lambda *a, **kw: replace(config(*a, **kw), tick_limit=None)),
    )


def test_a_stop_interrupts_the_call_running(scripted, monkeypatch):
    """The tool call is stopped where it runs, not waited out: code
    that would never end does, and the turn ends stopped."""
    _no_tick_limit(monkeypatch)
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    started = client.post("/api/sessions/s1/chat", json={"message": FOREVER})
    _await(lambda: session.running_call is not None)
    t0 = time.monotonic()
    assert client.post("/api/sessions/s1/cancel", json={}).status_code == 200
    events = _collect_until_done(client, "s1", since=started.json()["since"])

    assert time.monotonic() - t0 < 5
    assert _notices(events) == ["turn stopped"]  # nothing to wait on
    # the call ends in the transcript, failed, and says why, on agno too
    (end,) = [e for e in events if e["type"] == "tool_end"]
    assert end["is_error"] and "(stopped by the user)" in end["result"]
    runs = _stored_runs(registry, "s1")
    assert "stopped by the user" in runs[-1].messages[-1].content


def test_a_stop_leaves_the_next_turn_alone(scripted, monkeypatch):
    """The stopped turn's task goes on after its `done` (naming the
    session, a second model run), and the next turn may start meanwhile:
    the stop's interrupts end with its own run, not with that task."""
    import threading

    _no_tick_limit(monkeypatch)
    naming = threading.Event()

    async def slow_naming(session, registry, source):
        await asyncio.to_thread(naming.wait, 30)

    monkeypatch.setattr(turns, "_name_the_session", slow_naming)
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    try:
        started = client.post("/api/sessions/s1/chat", json={"message": FOREVER})
        _await(lambda: session.running_call is not None)
        assert client.post("/api/sessions/s1/cancel", json={}).status_code == 200
        _collect_until_done(client, "s1", since=started.json()["since"])
        assert not session.turn_task.done()  # still naming the session

        timed = (
            "import time\nt = time.time()\n"
            "while time.time() - t < 1.5:\n    pass\nprint('finished')"
        )
        message = f"!tool run_python {json.dumps({'code': timed})}\n!text done"
        _await(lambda: not session.busy)
        events = _collect_until_done(
            client,
            "s1",
            since=client.post(
                "/api/sessions/s1/chat", json={"message": message}
            ).json()["since"],
        )
        (end,) = [e for e in events if e["type"] == "tool_end"]
        assert "finished" in end["result"], end["result"]
    finally:
        naming.set()


class _Blocks:
    """A host object whose call blocks in the host, where a stop can't
    cut it short, as a ``web`` or ``media`` call does (a sandboxed
    ``time.sleep`` ends on a stop). ``entered`` is set once a call is
    blocking in it."""

    def __init__(self) -> None:
        self.entered = threading.Event()

    def sleep(self, seconds: float) -> None:
        self.entered.set()
        time.sleep(seconds)


def test_a_stop_says_what_it_is_waiting_on(scripted, monkeypatch):
    """A single blocking call runs out though interrupted; the
    transcript says what the stop waits on rather than look ignored.
    The call is killed, so it lands nothing when it runs out."""
    monkeypatch.setattr(turns, "STOP_NOTICE_AFTER", 0.3)
    blocks = _Blocks()
    monkeypatch.setattr(sessions_mod, "_agent_host_objects", lambda: {"blocks": blocks})
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    started = client.post(
        "/api/sessions/s1/chat",
        json={"message": '!tool run_python {"code": "blocks.sleep(3)"}'},
    )
    # blocking in the host, not only reported started: a call stopped
    # before it reaches its thread never runs, and leaves nothing to wait on
    _await(blocks.entered.is_set)
    assert client.post("/api/sessions/s1/cancel", json={}).status_code == 200
    events = _collect_until_done(client, "s1", since=started.json()["since"])

    waiting, stopped = _notices(events)
    assert re.fullmatch(
        r"stopping after the running call finishes \(run_python, \ds so far\)",
        waiting,
    ), waiting
    assert stopped == "turn stopped"
    (call,) = session.call_table.calls()
    assert call.state == "killed"


def test_a_stop_during_the_wait_is_not_resumed(scripted, monkeypatch):
    """The wait before a resume is part of the turn, and the stop button
    reaches it: the run is kept as stopped by the user instead of being
    resumed, and the turn does not sit out the rest of the wait."""
    monkeypatch.setattr(turns, "RESUME_BACKOFFS", (30, 30, 30))
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    started = client.post("/api/sessions/s1/chat", json={"message": WRITE_FAIL_ANSWER})
    since = started.json()["since"]
    _await(
        lambda: (
            RESUMING
            in _notices(
                client.get(f"/api/sessions/s1/events?since={since}&wait=0").json()[
                    "events"
                ]
            )
        )
    )
    t0 = time.monotonic()
    assert client.post("/api/sessions/s1/cancel", json={}).status_code == 200
    events = _collect_until_done(client, "s1", since=since)
    assert time.monotonic() - t0 < 5

    assert _notices(events) == [RESUMING, "turn stopped"]
    assert "error" not in [e["type"] for e in events]
    assert _prose(events) == ""
    runs = _stored_runs(registry, "s1")
    assert len(runs) == 1
    assert "stopped by the user" in runs[0].messages[-1].content
    assert session.ws.files.fs.read("/workspace/a.txt") == b"A"


def test_a_host_write_during_the_turn_survives_a_provider_error(scripted):
    """A file the human adds while the agent works — an upload, say — is
    not the agent's to undo. A provider error mid-turn leaves it where
    it is, alongside everything the turn wrote."""
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    script = (
        '!tool file_write {"path": "/workspace/a.txt", "content": "A"}\n'
        '!tool run_python {"code": "import time; time.sleep(2)"}\n'
        "!fail provider overloaded\n"
        "!text all set"
    )
    started = client.post("/api/sessions/s1/chat", json={"message": script})
    since = started.json()["since"]
    _await(
        lambda: any(
            e["type"] == "tool_start" and e["name"] == "run_python"
            for e in client.get(f"/api/sessions/s1/events?since={since}&wait=0").json()[
                "events"
            ]
        )
    )
    session.ws.files.write("/workspace/upload.txt", "from the human")
    events = _collect_until_done(client, "s1", since=since)

    assert _notices(events) == [RESUMING]
    assert _prose(events) == "all set"
    assert session.ws.files.fs.read("/workspace/upload.txt") == b"from the human"
    assert session.ws.files.fs.read("/workspace/a.txt") == b"A"


def test_a_note_delivered_before_a_provider_error_is_not_delivered_again(
    scripted, monkeypatch
):
    """The resumed run keeps the tool result the note rode out on, so
    the model read it once and is not handed it again — not on the
    resume, and not as a follow-up turn. (With detaching off, so the
    note rides out on the call's own result.)"""
    monkeypatch.setenv("NONTAINER_STUDIO_DETACH", "off")
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")

    started = client.post("/api/sessions/s1/chat", json={"message": SLOW_FAIL_ANSWER})
    _await(lambda: session.busy)
    time.sleep(0.5)
    queued = client.post(
        "/api/sessions/s1/chat", json={"message": "switch the chart to a log scale"}
    )
    assert queued.status_code == 202

    events = _collect_until_done(client, "s1", since=started.json()["since"])
    kinds = [e["type"] for e in events]
    assert _notices(events) == [RESUMING]
    assert _prose(events) == "all set"
    assert kinds.count("interject") == 1
    assert kinds.count("user") == 1  # no follow-up turn carried it again

    carried = [
        m
        for m in _stored_messages(registry, "s1")
        if "switch the chart to a log scale" in str(m.content)
    ]
    assert len(carried) == 1
    assert [n for n in loops.notes_read(session) if "log scale" in n] == [
        carried[0].content
    ]
    assert session.inbox.pending() == []
    assert session.inbox.delivered() == []


def test_a_session_opens_with_the_studios_ignore_patterns(studio):
    """What tools cache inside a workspace (`__pycache__/`,
    `.pytest_cache/`) is never a session's work; everything outside the
    root already is not, by nontainer's own rule."""
    from nontainer_studio.config import WORKSPACE_IGNORE

    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws
    assert ws.ignore == WORKSPACE_IGNORE
    ws.files.write("/workspace/__pycache__/m.cpython-313.pyc", b"\0")
    ws.files.write("/workspace/app/main.py", "x = 1\n")
    assert ws._ignores("/workspace/__pycache__/m.cpython-313.pyc")
    assert ws._ignores("/tmp/scratch.mjs")
    assert not ws._ignores("/workspace/app/main.py")


def test_a_granted_modules_skill_joins_the_starter_set_resolved(tmp_path, monkeypatch):
    """A library granted to the sandbox may ship skills (`<pkg>/skills/`).
    Grants come in preset groups, so they are flattened first; the
    skill joins the starter set and its conditional blocks resolve like
    any starter skill's. One inside a zip is read rather than mounted."""
    import sys
    import zipfile
    from types import SimpleNamespace

    skill = (
        "---\nname: using-skilllib\ndescription: how to drive skilllib\n---\n"
        "<!--if:commands-->\ntermish here\n<!--endif-->\n"
        "<!--if:no-commands-->\nreal bash here\n<!--endif-->\n"
    )
    pkg = tmp_path / "skilllib"
    (pkg / "skills" / "using-skilllib").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "skills" / "using-skilllib" / "SKILL.md").write_text(skill)
    archive = tmp_path / "zipped.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("ziplib/__init__.py", "")
        z.writestr(
            "ziplib/skills/zipped/SKILL.md", "---\nname: zipped\n---\nfrom a zip\n"
        )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.syspath_prepend(str(archive))
    import skilllib
    import ziplib

    try:
        group = [SimpleNamespace(module=skilllib), SimpleNamespace(module=ziplib)]
        files = sessions_mod.Registry._starter_files(
            commands=False, wsgit=False, modules=[group]
        )
        text = files["using-skilllib/SKILL.md"].decode()
        assert "real bash here" in text and "termish here" not in text
        assert "<!--if:" not in text
        assert files["zipped/SKILL.md"].decode().endswith("from a zip\n")
    finally:
        sys.modules.pop("skilllib", None)
        sys.modules.pop("ziplib", None)


def test_the_agent_tasks_skill_is_given_with_the_tasks_only():
    """The skill teaches ``agex``, which only an agex session holds: a
    session without it isn't told about it, here or in building-apps."""
    without = sessions_mod.Registry._starter_files(commands=True, wsgit=False)
    with_tasks = sessions_mod.Registry._starter_files(
        commands=True, wsgit=False, tasks=True
    )
    assert "agent-tasks/SKILL.md" not in without
    tasks = with_tasks["agent-tasks/SKILL.md"].decode()
    assert "Only with permission to spend a model call" in tasks
    assert "agex_stand_in" in tasks
    assert 'bind={"db": "testdb"' not in tasks
    remote = sessions_mod.Registry._starter_files(
        commands=False, wsgit=False, tasks=True
    )
    assert (
        b'bind={"db": "testdb", "agex": "agex_stand_in"}'
        in remote["agent-tasks/SKILL.md"]
    )
    assert "`agent-tasks`" not in without["building-apps/SKILL.md"].decode()
    assert "`agent-tasks`" in with_tasks["building-apps/SKILL.md"].decode()


@pytest.mark.agno_only("an agno session holds no agex tasks")
def test_an_agno_session_holds_no_agex_tasks(studio):
    client, registry = studio
    client.post("/api/sessions", json={"name": "s1"})
    ws = registry.get("s1").ws
    assert not {"agex", "agex_stand_in"} & set(ws.runtime.python_config.host_objects)
    assert not ws.files.fs.exists("/workspace/skills/agent-tasks/SKILL.md")


def test_model_catalog_only_browses_the_requested_provider(studio, monkeypatch):
    from nontainer_studio import model_catalog

    client, _ = studio
    monkeypatch.setenv("NONTAINER_STUDIO_MODEL", "dummy")
    monkeypatch.setenv("OPENAI_API_KEY", "private-key")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    calls = []
    monkeypatch.setattr(model_catalog, "_cache", {})
    monkeypatch.setattr(
        model_catalog, "_discover", lambda name: calls.append(name) or ["gpt-6-luna"]
    )
    assert "gpt-6-luna" in client.get("/api/models").text
    for name in ("dummy", "invalid", "google"):
        assert client.get("/api/models/" + name).status_code == 404
    assert not calls
    response = client.get("/api/models/openai")
    assert response.json() == {"models": ["gpt-6-luna"], "source": "provider"}
    assert "private-key" not in response.text
    assert calls == ["openai"]


def test_counter_simulation_in_a_terminal_call(scripted):
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    session = registry.get("s1")
    output = _terminal(
        client,
        "s1",
        "cp -r skills/building-apps/starters/counter/app . && "
        "ws-app-cron simulate tick --from 2030-01-02T00:00Z --for 3m",
    )
    assert "3 succeeded" in output, output
    testdb = session.ws.runtime.python_config.host_objects["testdb"]
    assert testdb.query("SELECT value, last_due FROM tick_counter") == [
        (3, "2030-01-02T00:03:00+00:00")
    ]
    assert not session.db.query("SELECT * FROM sqlite_master")


def test_live_schedule_status_in_a_terminal_call(scripted):
    client, registry = scripted
    client.post("/api/sessions", json={"name": "s1"})
    _terminal(client, "s1", "cp -r skills/building-apps/starters/counter/app .")
    token = registry.publish("s1")["token"]
    output = _terminal(client, "s1", "ws-app-cron status tick")
    assert '"source": "published"' in output and token not in output, output
    assert '"enabled": true' in output
    assert '"draft_differs": false' in output, output
    edited = _terminal(
        client, "s1", "echo changed > app/index.html && ws-app-cron status tick"
    )
    assert '"draft_differs": true' in edited, edited
    assert registry.app_schedule_status(token)["enabled"]
