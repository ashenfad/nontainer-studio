"""Real scheduled polls and scripted turns on both Studio harnesses."""

import asyncio
import json
import time

import loops
import pytest

from nontainer_studio import curator, dummy, memory, turns, wake_budget
from nontainer_studio.scheduling import StudioSchedules
from nontainer_studio.sessions import Registry

pytestmark = pytest.mark.usefixtures("loop")


@pytest.fixture
def studio(tmp_path, monkeypatch):
    monkeypatch.delenv("NONTAINER_STUDIO_DELEGATE_WAKES", raising=False)
    monkeypatch.delenv("NONTAINER_STUDIO_CURATOR_WAKES", raising=False)
    for flag in ("COMMONS", "DIRECTORY", "WSGIT", "CURATOR"):
        monkeypatch.setenv("NONTAINER_STUDIO_" + flag, "on")
    monkeypatch.setenv("NONTAINER_STUDIO_CURATOR_TOOL_CALLS", "12")
    monkeypatch.delenv("NONTAINER_STUDIO_EXECUTOR", raising=False)
    opened = []

    def start():
        r = Registry(
            store=tmp_path,
            model_factory=lambda *a: dummy.DummyModel(),
            default_model="dummy",
        )
        r.retitle = lambda *a: None
        opened.append(r)
        return r

    yield start
    if opened:
        opened[-1].close()


async def ask(reg, session, message):
    assert session.turn_lock.acquire(False)
    await turns._run_turn(session, message, reg)


def script(monkeypatch):
    original = dummy.read_script

    def planned(text):
        commands = [
            line for line in text.splitlines() if line.startswith("ws-git worktree add")
        ]
        if commands:
            ids = [c.split()[-1].split("@")[0] for c in commands]
            command = " && ".join(commands + ["echo durable > shared/memory/MEMORY.md"])
            return dummy.Script(
                tool_calls=[("terminal", json.dumps({"command": command}))],
                reply=[json.dumps(ids)],
            )
        return original(text)

    monkeypatch.setattr(dummy, "read_script", planned)
    try:
        from nontainer_studio import agex_dummy
    except ImportError:
        return
    monkeypatch.setattr(agex_dummy, "read_script", planned)


async def poll(clock, due):
    (work,) = clock.clock.tick(now=due)
    result = await asyncio.wrap_future(work)
    assert result.state == "ok", result
    return result.wake


async def settled(home):
    async with asyncio.timeout(10):
        while home.in_turn or home.inbox.pending():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("catalog", [False, True], ids=["curator", "with-skills"])
def test_review(studio, monkeypatch, catalog):
    script(monkeypatch)
    if catalog:
        monkeypatch.setenv("NONTAINER_STUDIO_SKILL_AUTHORS", "source")
        monkeypatch.setenv("NONTAINER_STUDIO_SHARED_SKILL_CATALOG", "on")
    reg = studio()
    home = reg.open(".memory")
    assert loops.tool_call_cap(home) == 12
    assert home.scheduled_budget.limit == 32
    assert home.wakes_left == 32
    home.ws.files.write("instructions.md", "Curate confirmed decisions.")
    home.ws.commit()
    source = reg.open("source")
    if catalog:
        source.ws.files.write(
            "shared-skills/stock/SKILL.md",
            "---\nname: stock\ndescription: Stock procedure\n---\nCount items.",
        )
        source.ws.commit()
    assert memory.WATCH + "\tadditions" in source.ws.terminal("ws-watch ls").stdout

    async def run():
        await ask(reg, source, "!text Hi")
        clock = StudioSchedules(reg)
        try:
            due = clock.list(home)[0]["next"]
            assert due > time.time()
            clock.clock.tick(now=due - 1)
            # Two polls while the session is reserved, then a single review.
            assert home.turn_lock.acquire(False)
            try:
                assert await poll(clock, due)
                assert await poll(clock, due + 300)
                assert not home.events
            finally:
                home.turn_lock.release()
            await settled(home)
            assert "Curate confirmed decisions." in loops.sent(home)
            assert loops.sent(home).count("Stock procedure") == int(catalog)
            assert "source" in json.loads(home.ws.files.read("cursors.json"))
            assert home.ws.files.read(curator.MEMORY) == b"durable\n"
            assert not await poll(clock, due + 600)
            # Even an edited check issuing redundant hints cannot cause
            # an unchanged review, consume budget or leave a wake loop.
            home.ws.files.write("check.py", "print('check anyway')\n")
            home.ws.commit()
            assert home.scheduled_budget.status()["remaining"] == 31
            before = list(home.events)
            assert await poll(clock, due + 900)
            await settled(home)
            assert home.events == before
            assert home.scheduled_budget.status()["remaining"] == 31
            assert home.wakes_left == 32
            assert not reg.may_wake(home)
            assert sum(e["type"] == "wake" for e in home.events) == 1
            await ask(reg, source, "!text next")
            assert "durable" in loops.sent(source)
            await ask(reg, source, "!text again")
            assert "durable" not in loops.sent(source)
            reader = reg.create()
            await ask(reg, reader, "!text hello")
            assert "durable" in loops.sent(reader)
            assert loops.sent(reader).count("Stock procedure") == int(catalog)
        finally:
            clock.clock.close()

    asyncio.run(run())


def test_rollover_when_busy_keeps_one_wake_and_resumes(studio, monkeypatch):
    script(monkeypatch)
    monkeypatch.setenv("NONTAINER_STUDIO_CURATOR_WAKES", "1")
    now = 100.0
    monkeypatch.setattr(wake_budget, "now", lambda: now)
    reg = studio()
    home = reg.open(".memory")
    source = reg.open("source")

    async def run():
        nonlocal now
        clock = StudioSchedules(reg)
        # Drive the real clock with explicit ticks and simulate timer expiry.
        monkeypatch.setattr(clock.clock, "start", lambda: None)
        clock.start()
        try:
            due = clock.list(home)[0]["next"]
            clock.clock.tick(now=due - 1)
            await ask(reg, source, "!text first")
            assert await poll(clock, due)
            await settled(home)
            assert home.scheduled_budget.status()["remaining"] == 0
            first = home.ws.files.read("cursors.json")
            home.human_spoke()
            assert home.scheduled_budget.retry_at() == 100 + wake_budget.DAY
            await ask(reg, source, "!text second")
            assert await poll(clock, due + 300)
            async with asyncio.timeout(5):
                while not clock._deferred:
                    await asyncio.sleep(0.01)
            assert await poll(clock, due + 600)
            assert len(home.inbox.pending()) == 1
            assert home.ws.files.read("cursors.json") == first
            assert sum(e["type"] == "wake" for e in home.events) == 1
            now += wake_budget.DAY
            clock._deferred[home.name].cancel()
            clock._retry_deferred(home.name)
            await settled(home)
            assert sum(e["type"] == "wake" for e in home.events) == 2
            assert home.ws.files.read("cursors.json") != first
            assert home.scheduled_budget.starts == (now,)
        finally:
            await clock.close()

    asyncio.run(run())


def test_retry_after_commit(studio, monkeypatch):
    script(monkeypatch)
    monkeypatch.setattr(turns, "SCHEDULE_RETRY_DELAYS", (0.03,))
    reg = studio()
    home = reg.open(".memory")
    original = memory.committed_reply
    attempts = []

    def fail_once(ws, run_id):
        reply = original(ws, run_id)
        attempts.append(run_id)
        if len(attempts) == 1:
            assert ws.files.read(curator.MEMORY) == b"durable\n"
            raise ValueError("lost receipt")
        return reply

    monkeypatch.setattr(memory, "committed_reply", fail_once)

    async def run():
        await ask(reg, reg.open("source"), "!text hello")
        clock = StudioSchedules(reg)
        try:
            due = clock.list(home)[0]["next"]
            clock.clock.tick(now=due - 1)
            assert await poll(clock, due)
            await settled(home)
            assert len(set(attempts)) == 2
            assert home.scheduled_budget.status()["remaining"] == 30
            assert home.wakes_left == 32
            assert "source" in json.loads(home.ws.files.read("cursors.json"))
            assert not home.schedule_failures
        finally:
            clock.clock.close()

    asyncio.run(run())


def test_lifecycle(studio, monkeypatch):
    monkeypatch.delenv("NONTAINER_STUDIO_CURATOR")
    reg = studio()
    old = reg.open("existing")
    assert ".memory" not in reg.known()
    assert not old.ws.files.exists("ws-watch.toml")
    reg.close()
    monkeypatch.setenv("NONTAINER_STUDIO_CURATOR", "1")
    monkeypatch.setenv("NONTAINER_STUDIO_CURATOR_CRON", "*/10 * * * *")
    reg = studio()
    home = reg.open(".memory")
    assert not reg.open("existing").ws.files.exists("ws-watch.toml")
    assert not home.ws.files.exists("ws-watch.toml")
    assert b"*/10" in home.ws.files.read("cron/review.cron")
    home.ws.files.write("instructions.md", "edited")
    home.ws.commit()
    head = home.ws.head
    new = reg.create()
    assert new.ws.terminal("ws-watch rm " + memory.WATCH).exit_code == 0
    new.ws.commit()
    fork = reg.fork(new, conversation="fresh")
    reg.open_delegate(new.name, new.name + ".child")
    assert {p.session for p in reg.curator_directory()} == {
        "existing",
        new.name,
        fork.name,
    }
    reg.close()
    reg = studio()
    assert reg.open(".memory").ws.head == head
    assert reg.open(".memory").ws.files.read("instructions.md") == b"edited"
    for name in (new.name, fork.name):
        assert memory.WATCH not in reg.open(name).ws.terminal("ws-watch ls").stdout
    reg.close()
    monkeypatch.delenv("NONTAINER_STUDIO_CURATOR")
    reg = studio()
    assert ".memory" not in reg.schedule_sessions()
    assert reg.open(".memory").ws.head == head
    assert not reg.create().ws.files.exists("ws-watch.toml")


def test_collision(studio, monkeypatch):
    monkeypatch.delenv("NONTAINER_STUDIO_CURATOR")
    reg = studio()
    ws = reg.open(".memory").ws
    ws.files.write("instructions.md", "mine")
    ws.commit()
    head = ws.head
    reg.close()
    monkeypatch.setenv("NONTAINER_STUDIO_CURATOR", "1")
    with pytest.raises(ValueError, match="ownership"):
        studio()
    monkeypatch.delenv("NONTAINER_STUDIO_CURATOR")
    assert studio().open(".memory").ws.head == head


def test_resume_provision(studio, monkeypatch):
    seed = curator.seed

    def broken(ws, *args):
        seed(ws, *args)
        raise RuntimeError("power loss")

    monkeypatch.setattr(curator, "seed", broken)
    with pytest.raises(RuntimeError, match="power loss"):
        studio()
    monkeypatch.setattr(curator, "seed", seed)
    reg = studio()
    assert reg.known() == {".memory"}
    assert reg.open(".memory").ws.files.exists(curator.MEMORY)


def test_existing_config(studio, caplog):
    ws = studio().open("reader").ws
    for text in ("paths = [\n", "paths = " + json.dumps([str(i) for i in range(8)])):
        ws.files.write("ws-watch.toml", text)
        memory.seed_watch(ws)
        assert ws.files.read("ws-watch.toml") == text.encode()
        assert "invalid or full" in caplog.text
        caplog.clear()


def test_grants_before_creation(studio, monkeypatch, tmp_path):
    for key, value in (
        ("EXECUTOR", "dud"),
        ("DIRECTORY", "off"),
        ("COMMONS", "off"),
        ("DELEGATE_WAKES", "0"),
    ):
        with monkeypatch.context() as patch:
            patch.setenv("NONTAINER_STUDIO_" + key, value)
            with pytest.raises(ValueError, match="requires"):
                studio()
    assert not (tmp_path / "sessions.json").exists()


def test_merge_preserves_user_declarations(studio):
    ws = studio().open("reader").ws
    original = '# preferences\npaths = ["x"] # keep\n[modes]\n"x" = "snapshot"\n'
    ws.files.write("ws-watch.toml", original)
    memory.seed_watch(ws)
    updated = ws.files.read("ws-watch.toml").decode()
    assert "# preferences" in updated and "# keep" in updated
    assert set(ws.terminal("ws-watch ls").stdout.splitlines()) == {
        "x\tsnapshot",
        memory.WATCH + "\tadditions",
    }
    opted = updated.replace("additions", "diff")
    for policy in (opted, "paths = []\n"):
        ws.files.write("ws-watch.toml", policy)
        memory.seed_watch(ws)
        assert ws.files.read("ws-watch.toml").decode() == policy
